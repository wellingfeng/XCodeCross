#!/usr/bin/env python3
from __future__ import annotations

import http.client
import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "xcross-ide"))

import server as ide_server  # noqa: E402

TEST_UDID = "A25E5598-1470-4B0E-8B04-6DB6748FBDE7"
PROT_UDID = "9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB"


class FakeSimWorkbench:
    def __init__(self) -> None:
        self.last_rpc = None

    def status(self):
        return {"ok": True, "running": True, "ready": True, "devices": [{"udid": TEST_UDID}]}

    def ensure(self, body):
        return {"ok": True, "url": "http://[::1]:12345", "token": "tok", "port": 12345, "vnc_port": 12346, "devices": []}

    def rpc_raw(self, method, path, body=None, timeout=45.0):
        self.last_rpc = (method, path, body)
        if PROT_UDID in path:
            return 403, json.dumps({"ok": False, "error": "protected_udid"}).encode(), "application/json"
        if path.endswith("/rawbin"):
            return 200, b"\x00\x01\xff", "application/octet-stream"
        return 200, json.dumps({"ok": True, "method": method, "path": path}).encode(), "application/json"

    def screenshot_bytes(self, udid, fmt="png"):
        if udid == PROT_UDID:
            return 403, b'{"ok": false, "error": "protected_udid"}'
        return 200, b"\x89PNG\r\n\x1a\nFAKEPNG"

    def sync_install(self, body):
        return {"ok": True, "bundleId": "com.test.fake"}

    def capture_frame(self, body):
        return {"ok": True, "path": "C:/fake/shot.png"}

    def start_logs_bridge(self, udid):
        return {"ok": True, "udid": udid, "running": True}

    def stop_logs_bridge(self):
        return {"ok": True, "running": False}

    def xctrace_templates(self):
        return {"ok": True, "templates": ["Time Profiler"]}


class SimServerRoutesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv, cls.app, cls.port = ide_server.start_server(port=0, initial_path=None, write_state=False)
        cls.fake_sw = FakeSimWorkbench()
        cls.app.sim_workbench = cls.fake_sw
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=5)

    def req(self, method: str, path: str, body: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        payload = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        st = resp.status
        ctype = resp.getheader("Content-Type") or ""
        conn.close()
        return st, ctype, data

    def test_status_and_ensure(self) -> None:
        st, _, data = self.req("GET", "/api/sim/status")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(data)["running"])
        st, _, data = self.req("POST", "/api/sim/ensure", {})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["port"], 12345)

    def test_rpc_proxy_preserves_status_and_json(self) -> None:
        st, _, data = self.req("POST", "/api/sim/rpc", {"method": "GET", "path": "/devices"})
        self.assertEqual(st, 200)
        j = json.loads(data)
        self.assertEqual(j["path"], "/devices")
        self.assertEqual(self.fake_sw.last_rpc, ("GET", "/devices", None))

        st, _, data = self.req("POST", "/api/sim/rpc", {"method": "POST", "path": f"/devices/{PROT_UDID}/shutdown", "body": {}})
        self.assertEqual(st, 403)
        self.assertEqual(json.loads(data)["error"], "protected_udid")

    def test_screenshot_png_and_protected_json(self) -> None:
        st, ctype, data = self.req("GET", f"/api/sim/screenshot?udid={TEST_UDID}")
        self.assertEqual(st, 200)
        self.assertTrue(ctype.startswith("image/png"))
        self.assertEqual(data[:4], b"\x89PNG")

        st, ctype, data = self.req("GET", f"/api/sim/screenshot?udid={PROT_UDID}")
        self.assertEqual(st, 403)
        self.assertIn("json", ctype)
        self.assertEqual(json.loads(data)["error"], "protected_udid")

    def test_sim_debug_mode_routed_via_debug_start(self) -> None:
        calls = []

        def fake_debug_start(body):
            calls.append(body)
            return {"ok": True, "started": True, "mode": body.get("mode")}

        self.app.sim_workbench.debug_start = fake_debug_start
        st, _, data = self.req("POST", "/api/debug/start", {"mode": "sim-dap", "udid": TEST_UDID})
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(data)["started"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["udid"], TEST_UDID)


if __name__ == "__main__":
    unittest.main()
