#!/usr/bin/env python3
from __future__ import annotations

import http.client
import json
import plistlib
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools" / "xcross-ide"))

import build_manager as bm_mod  # noqa: E402
import server as ide_server  # noqa: E402
import sim_workbench as sw_mod  # noqa: E402

TEST_UDID = "A25E5598-1470-4B0E-8B04-6DB6748FBDE7"
PROT_UDID = "9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB"
LANE2_UDID = "A4C34B16-ACC7-4EB6-BC79-5F4D56899D2B"
DUP1_UDID = "C03CC4F6-1111-4222-8333-444444444444"
DUP2_UDID = LANE2_UDID

RT_IOS = "com.apple.CoreSimulator.SimRuntime.iOS-26-5"


def make_catalog_payload() -> dict:
    return {
        "runtimes": [
            {"identifier": RT_IOS, "name": "iOS 26.5", "version": "26.5", "platform": "iOS", "isAvailable": True},
        ],
        "devicetypes": [
            {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro", "name": "iPhone 17 Pro"},
            {"identifier": "com.apple.CoreSimulator.SimDeviceType.iPad-Pro-13-inch-M5", "name": "iPad Pro 13-inch (M5)"},
            {"identifier": "com.apple.CoreSimulator.SimDeviceType.Watch-Ultra", "name": "Apple Watch Ultra"},
        ],
        "devices": {
            RT_IOS: [
                {"udid": PROT_UDID, "name": "iPhone 17 Pro", "state": "Shutdown", "isAvailable": True,
                 "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-17-Pro"},
                {"udid": DUP2_UDID, "name": "XCrossLane2", "state": "Shutdown", "isAvailable": True},
                {"udid": TEST_UDID, "name": "XCrossB2UE5", "state": "Shutdown", "isAvailable": True},
                {"udid": DUP1_UDID, "name": "XCrossLane2", "state": "Booted", "isAvailable": True},
                {"udid": "6532F366-530F-4C6C-9F5C-8F98D7030558", "name": "XCIDE_ParitySim", "state": "Shutdown", "isAvailable": True},
                {"udid": "11111111-2222-3333-4444-555555555555", "name": "iPad mini (A17 Pro)", "state": "Shutdown", "isAvailable": True,
                 "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPad-mini"},
                {"udid": "22222222-3333-4444-5555-666666666666", "name": "iPad Pro 13-inch (M5)", "state": "Booted", "isAvailable": True,
                 "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPad-Pro-13-inch-M5"},
                {"udid": "33333333-4444-5555-6666-777777777777", "name": "iPad Pro 11-inch (M5)", "state": "Shutdown", "isAvailable": True,
                 "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPad-Pro-11-inch"},
                {"udid": "44444444-5555-6666-7777-888888888888", "name": "OldUnavailableSim", "state": "Shutdown", "isAvailable": False},
            ],
        },
    }


def cp_ok(stdout=b"", stderr=b"", rc=0) -> subprocess.CompletedProcess:
    if isinstance(stdout, str):
        stdout = stdout.encode("utf-8")
    if isinstance(stderr, str):
        stderr = stderr.encode("utf-8")
    return subprocess.CompletedProcess(args=["simctl"], returncode=rc, stdout=stdout, stderr=stderr)


class SimDestCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sw = sw_mod.SimWorkbench(None)

    def test_catalog_parsing_flags_sort_and_default(self) -> None:
        payload = make_catalog_payload()
        with mock.patch.object(sw_mod.sim_sync, "simctl", return_value=cp_ok(json.dumps(payload))) as m_simctl:
            res = self.sw.list_destinations(refresh=True)
        self.assertTrue(res["ok"], res)
        sims = res["simulators"]
        names_udids = [(s["name"], s["udid"]) for s in sims]
        self.assertEqual(len(sims), 8)
        self.assertNotIn("OldUnavailableSim", [s["name"] for s in sims])

        expected_order = sorted([(s["name"], s["udid"]) for s in sims], key=lambda x: (x[0], x[1].upper()))
        self.assertEqual(names_udids, expected_order)
        # ASCII code-point order matches Xcode's destination list ordering.
        idx_par = [i for i, n in enumerate([s["name"] for s in sims]) if n == "XCIDE_ParitySim"][0]
        idx_b2 = [i for i, n in enumerate([s["name"] for s in sims]) if n == "XCrossB2UE5"][0]
        self.assertLess(idx_par, idx_b2)
        names_list = [s["name"] for s in sims]
        self.assertLess(names_list.index("iPad Pro 11-inch (M5)"), names_list.index("iPad Pro 13-inch (M5)"))
        self.assertLess(names_list.index("iPad Pro 13-inch (M5)"), names_list.index("iPad mini (A17 Pro)"))

        by_udid = {s["udid"]: s for s in sims}
        self.assertTrue(by_udid[PROT_UDID]["protected"])
        self.assertTrue(by_udid[LANE2_UDID]["busy_lane"])
        self.assertFalse(by_udid[TEST_UDID]["busy_lane"])
        self.assertFalse(by_udid[TEST_UDID]["protected"])
        self.assertTrue(by_udid[DUP1_UDID]["duplicate_name"])
        self.assertTrue(by_udid[DUP2_UDID]["duplicate_name"])
        self.assertFalse(by_udid[TEST_UDID]["duplicate_name"])
        self.assertTrue(by_udid["22222222-3333-4444-5555-666666666666"]["is_pad"])
        self.assertFalse(by_udid[TEST_UDID]["is_pad"])
        self.assertEqual(by_udid[TEST_UDID]["sdk"], "iphonesimulator")
        self.assertEqual(by_udid[TEST_UDID]["runtime_name"], "iOS 26.5")

        self.assertEqual(res["default_udid"], TEST_UDID)
        self.assertEqual(res["protected_udid"], PROT_UDID)
        self.assertEqual(len(res["device_types"]), 2)
        self.assertEqual(len(res["runtimes"]), 1)
        m_simctl.assert_called_once()

    def test_catalog_cache_and_simctl_failure(self) -> None:
        payload = make_catalog_payload()
        with mock.patch.object(sw_mod.sim_sync, "simctl", return_value=cp_ok(json.dumps(payload))) as m_simctl:
            r1 = self.sw.list_destinations(refresh=False)
            r2 = self.sw.list_destinations(refresh=False)
            self.assertTrue(r1["ok"] and r2["ok"])
            self.assertEqual(m_simctl.call_count, 1)

        self.sw._dest_cache = None
        with mock.patch.object(sw_mod.sim_sync, "simctl", return_value=cp_ok(stderr="boom", rc=1)):
            rf = self.sw.list_destinations(refresh=True)
        self.assertFalse(rf["ok"])
        self.assertEqual(rf["simulators"], [])
        self.assertIn("boom", rf["error"])


class SimDestActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sw = sw_mod.SimWorkbench(None)

    def test_protected_udid_blocks_every_action_without_simctl_or_ssh(self) -> None:
        with mock.patch.object(sw_mod.sim_sync, "simctl") as m_simctl, \
                mock.patch.object(sw_mod, "ssh_exec") as m_ssh, \
                mock.patch.object(self.sw, "show_sim_window", wraps=self.sw.show_sim_window) as m_win:
            for res in (
                self.sw.ensure_booted(PROT_UDID),
                self.sw.show_sim_window(PROT_UDID),
                self.sw.destination_action({"action": "boot", "udid": PROT_UDID}),
                self.sw.destination_action({"action": "shutdown", "udid": PROT_UDID}),
                self.sw.destination_action({"action": "show_window", "udid": PROT_UDID}),
            ):
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "protected_udid")
            m_simctl.assert_not_called()
            m_ssh.assert_not_called()

    def test_boot_already_booted_tolerated_and_bootstatus_checked(self) -> None:
        side_effects = [
            cp_ok(stderr="Unable to boot device in current state: Booted", rc=1),
            cp_ok(stdout="Boot status complete"),
        ]
        with mock.patch.object(sw_mod.sim_sync, "simctl", side_effect=side_effects) as m_simctl, \
                mock.patch.object(sw_mod, "ssh_exec", return_value=cp_ok()) as m_ssh:
            res = self.sw.destination_action({"action": "boot", "udid": TEST_UDID})
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["state"], "Booted")
        self.assertEqual(m_simctl.call_args_list[0].args[0], ["boot", TEST_UDID])
        self.assertEqual(m_simctl.call_args_list[1].args[0], ["bootstatus", TEST_UDID, "-b"])
        m_ssh.assert_not_called()

        with mock.patch.object(sw_mod.sim_sync, "simctl", side_effect=[cp_ok(rc=0), cp_ok(stdout="ok")]), \
                mock.patch.object(sw_mod, "ssh_exec", return_value=cp_ok()) as m_ssh2:
            res2 = self.sw.destination_action({"action": "boot", "udid": TEST_UDID, "open_window": True})
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(m_ssh2.call_count, 1)
        self.assertIn(TEST_UDID, m_ssh2.call_args.args[0])

        with mock.patch.object(sw_mod.sim_sync, "simctl", side_effect=[cp_ok(rc=0), cp_ok(stderr="bootstatus timeout", rc=2)]):
            rfail = self.sw.ensure_booted(TEST_UDID, open_window=False)
        self.assertFalse(rfail["ok"])
        self.assertIn("bootstatus", rfail["error"])

    def test_boot_hard_failure_does_not_run_bootstatus(self) -> None:
        with mock.patch.object(sw_mod.sim_sync, "simctl", return_value=cp_ok(stderr="Unable to find device", rc=1)) as m_simctl:
            res = self.sw.ensure_booted(TEST_UDID, open_window=False)
        self.assertFalse(res["ok"])
        self.assertEqual(m_simctl.call_count, 1)

    def test_shutdown_and_create(self) -> None:
        with mock.patch.object(sw_mod.sim_sync, "simctl", return_value=cp_ok(stderr="Device is already shutdown", rc=1)) as m_simctl:
            r = self.sw.destination_action({"action": "shutdown", "udid": TEST_UDID})
        self.assertTrue(r["ok"])
        self.assertEqual(m_simctl.call_args.args[0], ["shutdown", TEST_UDID])

        with mock.patch.object(sw_mod.sim_sync, "simctl") as m_simctl:
            rb = self.sw.destination_action({"action": "create", "name": "Bad\nName", "device_type": "dt", "runtime": "rt"})
            self.assertFalse(rb["ok"])
            self.assertTrue(rb["bad_request"])
            m_simctl.assert_not_called()

        with mock.patch.object(sw_mod.sim_sync, "simctl", return_value=cp_ok(stdout="ABCDEF12-3456-7890-ABCD-EF1234567890\n")) as m_simctl:
            rc = self.sw.destination_action({"action": "create", "name": "NewSim", "device_type": "dt-id", "runtime": RT_IOS})
        self.assertTrue(rc["ok"])
        self.assertEqual(rc["udid"], "ABCDEF12-3456-7890-ABCD-EF1234567890")
        self.assertEqual(m_simctl.call_args.args[0], ["create", "NewSim", "dt-id", RT_IOS])


class FakeDestSw:
    def __init__(self) -> None:
        self.last_refresh = None
        self.last_action = None

    def list_destinations(self, refresh=False):
        self.last_refresh = refresh
        return {"ok": True, "simulators": [{"udid": TEST_UDID, "name": "XCrossB2UE5", "state": "Shutdown"}], "default_udid": TEST_UDID}

    def destination_action(self, body):
        self.last_action = body
        if str(body.get("udid") or "") == PROT_UDID:
            return {"ok": False, "error": "protected_udid"}
        if body.get("action") == "create" and not body.get("name"):
            return {"ok": False, "bad_request": True, "error": "name required"}
        return {"ok": True, "udid": body.get("udid"), "state": "Booted"}


class SimDestServerRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv, cls.app, cls.port = ide_server.start_server(port=0, initial_path=None, write_state=False)
        cls.fake_sw = FakeDestSw()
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
        conn.close()
        return st, json.loads(data.decode("utf-8"))

    def test_get_destinations_refresh(self) -> None:
        st, j = self.req("GET", "/api/sim/destinations?refresh=1")
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])
        self.assertTrue(self.fake_sw.last_refresh)
        self.assertEqual(j["default_udid"], TEST_UDID)

    def test_post_action_codes_and_bad_request_stripped(self) -> None:
        st, j = self.req("POST", "/api/sim/destination/action", {"action": "boot", "udid": TEST_UDID})
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])

        st, j = self.req("POST", "/api/sim/destination/action", {"action": "boot", "udid": PROT_UDID})
        self.assertEqual(st, 403)
        self.assertEqual(j["error"], "protected_udid")

        st, j = self.req("POST", "/api/sim/destination/action", {"action": "create", "name": ""})
        self.assertEqual(st, 400)
        self.assertNotIn("bad_request", j)


class FakeDeploySw:
    def __init__(self, install_ok: bool = True, launch_ret: dict | None = None) -> None:
        self.calls: list[tuple] = []
        self.win_calls: list[dict] = []
        self.install_ok = install_ok
        self.launch_ret = launch_ret if launch_ret is not None else {"ok": True, "pid": 4321}

    def open_sim_window(self, body):
        self.win_calls.append(dict(body or {}))
        return {"ok": True, "udid": body.get("udid"), "already_open": False}

    def ensure_booted(self, udid, timeout_s=120.0, open_window=True):
        self.calls.append(("boot", udid))
        return {"ok": True, "udid": udid}

    def sync_install(self, body):
        self.calls.append(("install", body["udid"], body["app_path"]))
        if not self.install_ok:
            return {"ok": False, "error": "install failed"}
        return {"ok": True, "bundleId": "com.xcross.test.dest", "udid": body["udid"]}

    def tool(self, udid, name, params=None, timeout=60.0):
        self.calls.append(("tool", udid, name, dict(params or {})))
        return self.launch_ret


class BuildManagerSimDeployTests(unittest.TestCase):
    def _drain_events(self, q: queue.Queue) -> list[dict]:
        out = []
        while True:
            try:
                out.append(q.get_nowait())
            except queue.Empty:
                return out

    def test_deploy_and_launch_to_exact_udid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "MySim.app"
            app_dir.mkdir()
            with open(app_dir / "Info.plist", "wb") as f:
                plistlib.dump({"CFBundleIdentifier": "com.xcross.test.dest"}, f)

            bus = bm_mod.EventBus()
            q = bus.subscribe()
            bm = bm_mod.BuildManager(bus)
            fake_sw = FakeDeploySw()
            bm.sim_workbench = fake_sw

            logs: list[str] = []
            ok = bm._deploy_and_launch("iphonesimulator", str(app_dir), "", "", "macmini", "lane3", logs, sim_udid=TEST_UDID)
            self.assertTrue(ok, logs)
            self.assertEqual(fake_sw.win_calls, [{"udid": TEST_UDID, "focus": True}])
            self.assertEqual(fake_sw.calls[0], ("boot", TEST_UDID))
            self.assertEqual(fake_sw.calls[1][0:2], ("install", TEST_UDID))
            self.assertEqual(fake_sw.calls[2][0:3], ("tool", TEST_UDID, "launch"))
            self.assertEqual(fake_sw.calls[2][3]["bundleId"], "com.xcross.test.dest")

            evs = [m for m in self._drain_events(q) if m.get("event") == "sim_run_started"]
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]["data"]["udid"], TEST_UDID)
            self.assertEqual(evs[0]["data"]["bundle_id"], "com.xcross.test.dest")

    def test_deploy_refuses_protected_and_propagates_install_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            app_dir = Path(td) / "MySim.app"
            app_dir.mkdir()
            bus = bm_mod.EventBus()
            bm = bm_mod.BuildManager(bus)
            fake_sw = FakeDeploySw()
            bm.sim_workbench = fake_sw

            ok = bm._deploy_to_sim_udid(PROT_UDID, str(app_dir), "", [])
            self.assertFalse(ok)
            self.assertEqual(fake_sw.calls, [])

            fail_sw = FakeDeploySw(install_ok=False)
            bm.sim_workbench = fail_sw
            ok2 = bm._deploy_to_sim_udid(TEST_UDID, str(app_dir), "", [])
            self.assertFalse(ok2)
            self.assertEqual([c[0] for c in fail_sw.calls], ["boot", "install"])

            for bad_launch in ({"ok": False, "pid": -1, "error": "SBMainWorkspace denied"}, {"ok": True, "pid": -1}, {"ok": True, "pid": 0}):
                neg_q = bus.subscribe()
                bad_sw = FakeDeploySw(launch_ret=bad_launch)
                bm.sim_workbench = bad_sw
                ok3 = bm._deploy_to_sim_udid(TEST_UDID, str(app_dir), "", [])
                self.assertFalse(ok3, f"should fail for launch_ret={bad_launch}")
                evs = self._drain_events(neg_q)
                self.assertFalse(any(e.get("event") == "sim_run_started" for e in evs))

    def test_start_build_rejects_protected_udid_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / "UniqueSimDestProtGuard2027.xcodeproj"
            proj.mkdir()
            bus = bm_mod.EventBus()
            bm = bm_mod.BuildManager(bus)
            res = bm.start_build({
                "project": str(proj),
                "sdk": "iphonesimulator",
                "sim_udid": PROT_UDID,
                "action": "run",
            })
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "protected_udid")
            self.assertIsNone(bm._proc)
            work_root = bm_mod.XCROSS_ROOT / ".ultragamestudio" / "temp" / "ide_builds" / proj.stem
            self.assertFalse(work_root.exists())


class TestRunRemotePythonTransport(unittest.TestCase):
    def test_large_payload_travels_in_stdin_not_command_line(self) -> None:
        import base64
        import sim_sync

        captured: dict[str, object] = {}

        def fake_ssh_run(remote_cmd: str, timeout: float = 120.0, input_bytes: bytes | None = None):
            captured["remote_cmd"] = remote_cmd
            captured["input_bytes"] = input_bytes
            return subprocess.CompletedProcess([], 0, b'{"ok": true}\n', b"")

        big_payload = {"files": [f"dir/file_{i}.png" for i in range(4000)]}
        with mock.patch.object(sim_sync, "ssh_run", side_effect=fake_ssh_run):
            res = sim_sync.run_remote_python("print('hi')\n", big_payload, timeout=30)

        self.assertEqual(res, {"ok": True})
        remote_cmd = str(captured["remote_cmd"])
        self.assertLess(len(remote_cmd), 200)
        raw_in = bytes(captured["input_bytes"] or b"")
        expected_b64 = base64.b64encode(json.dumps(big_payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
        self.assertIn(expected_b64.encode("ascii"), raw_in)
        self.assertNotIn(expected_b64.encode("ascii"), remote_cmd.encode("ascii"))
        self.assertIn(b"_sys.argv = ['-', '", raw_in)


class SimWindowsUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sw = sw_mod.SimWorkbench(None)
        self.sw.http_base_url = "http://127.0.0.1:18765"
        tmp = tempfile.TemporaryDirectory(prefix="xc_simwin_test_")
        self.addCleanup(tmp.cleanup)
        self.sw._sim_win_dir_override = tmp.name

    def test_protected_and_empty_udid_never_spawn_window(self) -> None:
        with mock.patch.object(sw_mod.subprocess, "Popen") as m_popen:
            for body in (
                {"udid": PROT_UDID},
                {"action": "open", "udid": PROT_UDID.lower()},
            ):
                r = self.sw.open_sim_window(body) if "action" not in body else self.sw.handle_windows_request(body)
                self.assertFalse(r["ok"])
                self.assertEqual(r["error"], "protected_udid")
            for r in (
                self.sw.open_sim_window({"udid": ""}),
                self.sw.handle_windows_request({"action": "close", "udid": ""}),
                self.sw.handle_windows_request({"action": "report_state", "state": {}}),
                self.sw.save_sim_screenshot({"udid": ""}),
            ):
                self.assertFalse(r["ok"])
                self.assertTrue(r.get("bad_request"), r)
            m_popen.assert_not_called()

    def test_already_open_focuses_without_new_process(self) -> None:
        self.sw._sim_wins[TEST_UDID] = {
            "udid": TEST_UDID, "pid": 1234, "hwnd": 5678, "name": "XCrossB2UE5",
            "os_version": "26.5", "ratio": 0.461, "proc": None, "state_file": "",
        }
        with mock.patch.object(self.sw, "_hwnd_alive", return_value=True), \
                mock.patch.object(self.sw, "_focus_hwnd", return_value=True) as m_focus, \
                mock.patch.object(sw_mod.subprocess, "Popen") as m_popen:
            r = self.sw.open_sim_window({"udid": TEST_UDID, "focus": True})
            self.assertTrue(r["ok"])
            self.assertTrue(r["already_open"])
            self.assertEqual(r["hwnd"], 5678)
            m_focus.assert_called_once_with(5678)
            m_popen.assert_not_called()

            with mock.patch.object(self.sw, "_win32_user32", return_value=None):
                c = self.sw.close_sim_window(TEST_UDID)
            self.assertTrue(c["ok"])

    def test_close_posts_wm_close_only(self) -> None:
        self.sw._sim_wins[TEST_UDID] = {
            "udid": TEST_UDID, "pid": 1234, "hwnd": 5678, "name": "XCrossB2UE5",
            "proc": None, "state_file": "",
        }
        u = mock.MagicMock()
        u.PostMessageW.return_value = True
        with mock.patch.object(self.sw, "_hwnd_alive", return_value=True), \
                mock.patch.object(self.sw, "_win32_user32", return_value=u):
            r = self.sw.close_sim_window(TEST_UDID)
        self.assertTrue(r["closed"])
        args = u.PostMessageW.call_args.args
        self.assertEqual(int(args[1]), 0x0010)

    def test_report_state_and_list_attachment(self) -> None:
        self.sw._sim_wins[TEST_UDID] = {
            "udid": TEST_UDID, "pid": 1234, "hwnd": 5678, "name": "XCrossB2UE5",
            "os_version": "26.5", "ratio": 0.461, "proc": None, "state_file": "",
        }
        with mock.patch.object(self.sw, "_hwnd_alive", return_value=True):
            rr = self.sw.handle_windows_request({
                "action": "report_state", "udid": TEST_UDID,
                "state": {"mode": "avcc", "firstFrameRendered": True},
            })
            self.assertTrue(rr["ok"])
            lst = self.sw.list_sim_windows()
        self.assertTrue(lst["ok"])
        self.assertEqual(len(lst["windows"]), 1)
        self.assertEqual(lst["windows"][0]["client_state"]["mode"], "avcc")
        self.assertTrue(lst["windows"][0]["client_state"]["firstFrameRendered"])

    def test_client_state_ignores_stale_and_previous_session(self) -> None:
        import time as _time
        self.sw._sim_wins[TEST_UDID] = {
            "udid": TEST_UDID, "pid": 1234, "hwnd": 5678, "name": "XCrossB2UE5",
            "os_version": "26.5", "ratio": 0.461, "proc": None, "state_file": "",
            "opened_at": _time.time(),
        }
        # Old window's report from before this window opened must not leak into it
        self.sw._sim_win_client_state[TEST_UDID] = {
            "state": {"mode": "avcc", "liveShown": True},
            "at": _time.time() - 5.0,
        }
        with mock.patch.object(self.sw, "_hwnd_alive", return_value=True):
            lst = self.sw.list_sim_windows()
            self.assertIsNone(lst["windows"][0]["client_state"])

            # Fresh report from this session is returned
            self.sw.handle_windows_request({
                "action": "report_state", "udid": TEST_UDID,
                "state": {"mode": "avcc", "liveShown": True},
            })
            lst2 = self.sw.list_sim_windows()
            self.assertEqual(lst2["windows"][0]["client_state"]["mode"], "avcc")

            # Report older than 10s is expired
            self.sw._sim_win_client_state[TEST_UDID]["at"] = _time.time() - 30.0
            lst3 = self.sw.list_sim_windows()
            self.assertIsNone(lst3["windows"][0]["client_state"])

            # Prune removes dead window together with cached client state
            self.sw._hwnd_alive = mock.MagicMock(return_value=False)
            self.sw._prune_sim_windows()
            self.assertNotIn(TEST_UDID, self.sw._sim_win_client_state)

    def test_open_window_preserves_antithrottling_args_without_debug_port(self) -> None:
        import os as _os
        state_dir = Path(self.sw._sim_win_dir_override)

        class _FakeProc:
            pid = 43210
            returncode = None

            def poll(self):
                return None

        def _fake_popen(cmd, **kw):
            sf = Path(cmd[cmd.index("--state-file") + 1])
            sf.write_text('{"hwnd": 6789}', encoding="utf-8")
            _fake_popen.kwargs = kw
            _fake_popen.cmd = cmd
            return _FakeProc()

        env = dict(_os.environ)
        env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = "--disable-background-timer-throttling --remote-debugging-port=9999"
        env.pop("XC_SIM_WIN_DEBUG_CDP", None)
        with mock.patch.dict(_os.environ, env, clear=True), \
                mock.patch.object(sw_mod.subprocess, "Popen", side_effect=_fake_popen), \
                mock.patch.object(self.sw, "_hwnd_alive", return_value=True), \
                mock.patch.object(self.sw, "_focus_hwnd", return_value=True):
            r = self.sw.open_sim_window({"udid": TEST_UDID, "name": "XCrossB2UE5", "focus": False})
            self.assertTrue(r["ok"], r)
            args = _fake_popen.kwargs["env"].get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
            self.assertIn("--disable-background-timer-throttling", args)
            self.assertNotIn("--remote-debugging-port", args)
            self.assertIsNone(self.sw.list_sim_windows()["windows"][0]["client_state"])

            r2 = self.sw.open_sim_window({"udid": TEST_UDID, "name": "XCrossB2UE5", "focus": False, "debug_cdp": True})
            # Reopen after simulated close
            self.assertTrue(r2.get("already_open") or r2.get("ok"))

    def test_save_screenshot_writes_png_and_blocks_protected(self) -> None:
        fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(Path, "home", return_value=Path(td)) as _hp, \
                mock.patch.object(self.sw, "screenshot_bytes", return_value=(200, fake_png)) as m_shot:
            (Path(td) / "Desktop").mkdir()
            r = self.sw.save_sim_screenshot({"udid": TEST_UDID, "name": "XCrossB2UE5"})
            self.assertTrue(r["ok"], r)
            p = Path(r["path"])
            self.assertTrue(p.is_file())
            self.assertEqual(p.read_bytes(), fake_png)
            self.assertIn("XCrossB2UE5", p.name)
            self.assertTrue(p.parent.name == "Desktop")
            m_shot.assert_called_once()

            rp = self.sw.save_sim_screenshot({"udid": PROT_UDID})
            self.assertFalse(rp["ok"])
            self.assertEqual(rp["error"], "protected_udid")
            self.assertEqual(m_shot.call_count, 1)


class SimWindowsRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv, cls.app, cls.port = ide_server.start_server(port=0, initial_path=None, write_state=False)

        class _Sw:
            def __init__(self):
                self.bodies = []

            def list_sim_windows(self):
                return {"ok": True, "windows": [{"udid": TEST_UDID, "hwnd": 11}]}

            def handle_windows_request(self, body):
                self.bodies.append(body)
                a = body.get("action")
                if body.get("udid") == PROT_UDID and a != "report_state":
                    return {"ok": False, "error": "protected_udid"}
                if not body.get("udid") and a != "list":
                    return {"ok": False, "bad_request": True, "error": "udid required"}
                return {"ok": True, "udid": body.get("udid"), "already_open": False}

        cls.fake_sw = _Sw()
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
        conn.close()
        return st, json.loads(data.decode("utf-8"))

    def test_windows_endpoints_status_codes_and_static_page(self) -> None:
        st, j = self.req("GET", "/api/sim/windows")
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])
        self.assertEqual(j["windows"][0]["udid"], TEST_UDID)

        st, j = self.req("POST", "/api/sim/windows", {"action": "open", "udid": PROT_UDID})
        self.assertEqual(st, 403)
        self.assertEqual(j["error"], "protected_udid")

        st, j = self.req("POST", "/api/sim/windows", {"action": "close", "udid": ""})
        self.assertEqual(st, 400)
        self.assertNotIn("bad_request", j)

        st, j = self.req("POST", "/api/sim/windows", {"action": "open", "udid": TEST_UDID})
        self.assertEqual(st, 200)
        self.assertTrue(j["ok"])

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/sim-window.html?udid=" + TEST_UDID)
        resp = conn.getresponse()
        html = resp.read().decode("utf-8")
        conn.close()
        self.assertEqual(resp.status, 200)
        self.assertIn('id="btn-home"', html)
        self.assertIn('id="btn-shot"', html)
        self.assertIn("/sim-window.js", html)


if __name__ == "__main__":
    unittest.main()
