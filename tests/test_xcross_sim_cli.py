#!/usr/bin/env python3
from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "xcross-cli"))
sys.path.insert(0, str(ROOT / "tools" / "xcross-ide"))

import xcross  # noqa: E402
from xcross_sim_cli import PROTECTED_UDID, execute_sim  # noqa: E402
from sim_workbench import SimWorkbench  # noqa: E402

TEST_UDID = "A25E5598-1470-4B0E-8B04-6DB6748FBDE7"


def _png_bytes(gray: int) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("L", (64, 64), color=gray).save(buf, format="PNG")
    return buf.getvalue()


class FakeWorkbench:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.stopped = False
        self.png = _png_bytes(128)

    def stop(self) -> None:
        self.stopped = True

    def ensure(self, body):
        self.calls.append(("ensure", body))
        return {"ok": True, "url": "http://[::1]:12345", "token": "tok", "devices": []}

    def status(self):
        self.calls.append(("status",))
        return {"ok": True, "running": False, "devices": []}

    def rpc_json(self, method, path, body=None, timeout=45.0):
        self.calls.append(("rpc_json", method, path, body))
        if path.endswith("/ax"):
            return {"children": [{"label": "General", "role": "AXButton", "x": 10, "y": 20, "w": 100, "h": 44}]}
        return {"ok": True, "echoPath": path, "echoBody": body}

    def rpc_raw(self, method, path, body=None, timeout=45.0):
        self.calls.append(("rpc_raw", method, path, body))
        return 200, b"mp4data", "application/octet-stream"

    def tool(self, udid, tool_name, params=None, timeout=60.0):
        self.calls.append(("tool", udid, tool_name, params))
        return {"ok": True, "tool": tool_name, "udid": udid, "params": params}

    def input_event(self, udid, payload, timeout=30.0):
        self.calls.append(("input", udid, payload))
        return {"ok": True, "input": payload}

    def screenshot_bytes(self, udid, fmt="png"):
        self.calls.append(("screenshot", udid, fmt))
        return 200, self.png

    def sync_install(self, body):
        self.calls.append(("install", body))
        return {"ok": True, "installed": body["app_path"]}

    def xctrace_templates(self):
        return {"ok": True, "templates": ["Time Profiler"]}

    def xctrace_record(self, body):
        self.calls.append(("profile", body))
        return {"ok": True, "summary": {"rows": 5}}


class XCrossSimCliTests(unittest.TestCase):
    def parse(self, argv: list[str]):
        return xcross.build_parser().parse_args(argv)

    def test_parser_registers_sim_and_agent_black_check(self) -> None:
        a = self.parse(["sim", "tap", "-u", TEST_UDID, "--point", "0.2,0.3", "--json"])
        self.assertEqual(a.sim_op, "tap")
        self.assertTrue(a.json)
        self.assertTrue(callable(a.func))
        a1 = self.parse(["install", "ios-sim", "--lane", "lane1"])
        self.assertFalse(a1.agent_black_check)
        a2 = self.parse(["install", "ios-sim", "--lane", "lane1", "--agent-black-check"])
        self.assertTrue(a2.agent_black_check)

    def test_protected_udid_blocked_before_workbench_creation(self) -> None:
        def forbidden_factory():
            raise AssertionError("workbench factory must not be called for protected UDID")

        cases = [
            ["sim", "tap", "-u", PROTECTED_UDID, "--x", "0.5", "--y", "0.5"],
            ["sim", "shutdown", "-u", PROTECTED_UDID.lower()],
            ["sim", "boot", "-u", PROTECTED_UDID],
            ["sim", "type", "-u", PROTECTED_UDID, "hello"],
            ["sim", "install", "-u", PROTECTED_UDID, "C:/tmp/Foo.app"],
            ["sim", "simctl", "--", "shutdown", PROTECTED_UDID],
        ]
        for argv in cases:
            ns = self.parse(argv)
            r = execute_sim(ns, workbench_factory=forbidden_factory)
            self.assertFalse(r["ok"], argv)
            self.assertTrue(r.get("blocked"), argv)
            self.assertEqual(r["returncode"], 2, argv)

    def test_protected_simctl_list_readonly_allowed(self) -> None:
        fake = FakeWorkbench()
        ns = self.parse(["sim", "simctl", "-u", PROTECTED_UDID, "--", "list"])
        r = execute_sim(ns, workbench_factory=lambda: fake)
        self.assertTrue(r["ok"])
        self.assertTrue(fake.stopped)
        tool_calls = [c for c in fake.calls if c[0] == "rpc_json" and c[2] == "/tool"]
        self.assertTrue(tool_calls)
        self.assertEqual(tool_calls[-1][3], {"tool": "simctl", "args": ["list"]})

    def test_input_and_tool_parameter_mapping(self) -> None:
        fake = FakeWorkbench()
        ns = self.parse(["sim", "tap", "-u", TEST_UDID, "--point", "0.25,0.75"])
        r = execute_sim(ns, workbench_factory=lambda: fake)
        self.assertTrue(r["ok"])
        inp = [c for c in fake.calls if c[0] == "input"][-1][2]
        self.assertEqual(inp, {"type": "tap", "x": 0.25, "y": 0.75})

        ns = self.parse(["sim", "swipe", "-u", TEST_UDID, "--duration", "0.25"])
        execute_sim(ns, workbench_factory=lambda: fake)
        sw = [c for c in fake.calls if c[0] == "input"][-1][2]
        self.assertEqual(sw["duration_ms"], 250)

        ns = self.parse(["sim", "key", "-u", TEST_UDID, "0x28", "--modifiers", "cmd"])
        execute_sim(ns, workbench_factory=lambda: fake)
        kb = [c for c in fake.calls if c[0] == "input"][-1][2]
        self.assertEqual(kb["usage"], 40)
        self.assertEqual(kb["modifiers"], ["cmd"])

        ns = self.parse(["sim", "button", "-u", TEST_UDID, "home"])
        execute_sim(ns, workbench_factory=lambda: fake)
        bt = [c for c in fake.calls if c[0] == "input"][-1][2]
        self.assertEqual(bt, {"type": "button", "button": "home"})

        ns = self.parse(["sim", "statusbar", "-u", TEST_UDID, "--time", "9:41", "--battery", "100"])
        execute_sim(ns, workbench_factory=lambda: fake)
        tc = [c for c in fake.calls if c[0] == "tool"][-1]
        self.assertEqual(tc[2], "status_bar")
        self.assertEqual(tc[3]["batteryLevel"], 100)
        self.assertTrue(fake.stopped)

    def test_screenshot_black_frame_detection(self) -> None:
        fake = FakeWorkbench()
        fake.png = _png_bytes(0)
        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "black.png")
            ns = self.parse(["sim", "screenshot", "-u", TEST_UDID, "--out", out, "--fail-on-black"])
            r = execute_sim(ns, workbench_factory=lambda: fake)
            self.assertFalse(r["ok"])
            self.assertTrue(Path(out).is_file())
            self.assertTrue(r["blackCheck"]["isBlack"])

        fake2 = FakeWorkbench()
        fake2.png = _png_bytes(200)
        with tempfile.TemporaryDirectory() as td:
            out = str(Path(td) / "lit.png")
            ns = self.parse(["sim", "screenshot", "-u", TEST_UDID, "--out", out, "--fail-on-black"])
            r = execute_sim(ns, workbench_factory=lambda: fake2)
            self.assertTrue(r["ok"])
            self.assertFalse(r["blackCheck"]["isBlack"])

    def test_wait_label_matches_ax_tree(self) -> None:
        fake = FakeWorkbench()
        ns = self.parse(["sim", "wait", "-u", TEST_UDID, "--label", "general", "--timeout", "2"])
        r = execute_sim(ns, workbench_factory=lambda: fake)
        self.assertTrue(r["ok"])
        self.assertTrue(r["matched"])


class SimWorkbenchGuardTests(unittest.TestCase):
    def test_rpc_raw_blocks_protected_before_touching_tunnel(self) -> None:
        sw = SimWorkbench(None)
        sw._tunnel = object()  # has no .rpc — any tunnel access would blow up into 502
        st, raw, _ = sw.rpc_raw("POST", f"/devices/{PROTECTED_UDID}/shutdown", body={})
        self.assertEqual(st, 403)
        self.assertIn(b"protected_udid", raw)


if __name__ == "__main__":
    unittest.main()
