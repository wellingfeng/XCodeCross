"""LLDB command generation and stop validation without a host LLDB or iPhone."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/xcross-deploy"))
from xcross_device import lldb_bridge as bridge
from xcross_device import native_lldb as native
from xcross_device.errors import XCrossDeviceError


class LldbCommands(unittest.TestCase):
    def test_cpp_symbols_arent_file_lines(self):
        self.assertEqual(native.breakpoint_command("Game::Tick"), 'breakpoint set --name "Game::Tick"')
        self.assertEqual(native.breakpoint_command("0xf00"), "breakpoint set --address 0xf00")
        self.assertEqual(native.breakpoint_command(r"D:\My Engine\App.cpp:11"),
                         'breakpoint set --file "D:/My Engine/App.cpp" --line 11')
        for name in ("file.cpp:0", ":7", "", "bad\nquit", "x" + chr(96) + "1", "app\x00"):
            with self.assertRaises(ValueError):
                native.breakpoint_command(name)

    def test_remote_app_path_is_the_actual_executable(self):
        app = {"installed": True, "path": "/private/Test App.app", "executable": "Other"}
        self.assertEqual(bridge.executable_path(app), "/private/Test App.app/Other")
        for fields in ({"is_placeholder": True}, {"get_task_allow": False}, {"executable": "../x"}):
            with self.assertRaises(XCrossDeviceError):
                bridge.executable_path({**app, **fields})

    def test_synchronous_attach_follows_async_connect_and_detaches(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = native.DebugTarget(
                Path("new name"), Path("symbols"), Path(tmp), Path("Frameworks"),
                {"/ci/Engine": Path("my Engine"), "/ci/project": Path("other")},
            )
            cmds = native.attach_commands(target, 4321, "/dir/App.app/Different", 26, ["Tick"], batch=True)
        text = "\n".join(cmds)
        for part in ('target create --symfile "symbols" "new name"', "SetPlatformFileSpec",
                     '"/dir/App.app/Different"', '"/dir/App.app/Frameworks"', '"/ci/Engine" "my Engine"',
                     "SetAsync(True)", "process connect", "SetAsync(False)", "process attach --pid 26",
                     "process continue", "thread backtrace", "process detach", "quit"):
            self.assertIn(part, text)
        sequence = ["SetAsync(True)", "process connect", "SetAsync(False)", "process attach",
                    "breakpoint set", "process continue", "process detach"]
        positions = [text.index(part) for part in sequence]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("process kill", text)
        self.assertNotIn("process launch", text)

    def test_interactive_session_keeps_control(self):
        cmds = native.attach_commands(native.DebugTarget(), 1000, "/A.app/A", 1, [], batch=False)
        self.assertEqual(cmds[-1], "process attach --pid 1")
        self.assertNotIn("quit", cmds)
        check = "\n".join(native.check_commands(native.DebugTarget(), 1200))
        self.assertNotIn("process attach", check)
        self.assertIn("eStateConnected", check)

    def test_batch_success_needs_actually_matching_stop(self):
        data = {
            "uuid": "ID", "pid": 3, "breakpoint": True, "breakpoint_id": 1,
            "line": 17, "file": "Game.cpp", "function": "A::Tick()",
        }
        native.verify_stop(data, "ID", "Game.cpp:17", "A::Tick", 3)
        for wrong in (
            {"uuid": "OTHER"}, {"pid": 1}, {"breakpoint": False}, {"breakpoint_id": 2},
            {"line": 18}, {"function": "Tick"}, {"file": "Util.cpp"},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(XCrossDeviceError):
                native.verify_stop({**data, **wrong}, "ID", "Game.cpp:17", "A::Tick", 3)
        with self.assertRaises(XCrossDeviceError):
            native.verify_stop(data, "ID", "A::Tick", None, None)
        native.verify_stop({**data, "locations": 2}, "ID", "A::Tick", None, None)


class LldbAsync(unittest.IsolatedAsyncioTestCase):
    async def test_usb_requires_an_unambiguous_choice(self):
        devices = [{"udid": u, "connection_type": "USB"} for u in ("AB-CD", "EF")]
        devices.append({"udid": "GH", "connection_type": "Network"})
        with patch.object(bridge, "list_devices", return_value=devices):
            self.assertEqual(await bridge.select_usb("abcd"), "AB-CD")
            for wrong in (None, "GH"):
                with self.assertRaises(XCrossDeviceError):
                    await bridge.select_usb(wrong)

    async def test_persist_logs_and_ignore_echoed_lldb_commands(self):
        lines = asyncio.StreamReader()
        lines.feed_data(b'(lldb) script print("XCROSS_RESULT not-json")\nXCROSS_RESULT {"locations":1}\r\n')
        lines.feed_eof()
        proc = SimpleNamespace(stdout=lines, wait=AsyncMock(return_value=0), returncode=0)
        env = dict(os.environ)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(native.DebugTarget, "runtime", return_value=(Path("host-lldb"), env)),
            patch.object(asyncio, "create_subprocess_exec", return_value=proc) as start,
        ):
            log = Path(tmp) / "log"
            result = await native.execute_lldb(native.DebugTarget(), ["quit"], out=log)
            self.assertEqual(result["report"], {"locations": 1})
            self.assertIn("--no-lldbinit", start.call_args.args)
            self.assertIn("--batch", start.call_args.args)
            self.assertIn("XCROSS_RESULT", log.read_text(encoding="utf-8"))
            with self.assertRaises(FileExistsError):
                await native.execute_lldb(native.DebugTarget(), ["quit"], out=log)
            start.assert_called_once()

    async def test_timeout_ends_the_host_child(self):
        proc = SimpleNamespace(stdout=asyncio.StreamReader(), kill=Mock(), returncode=None, wait=AsyncMock())
        with (
            patch.object(native.DebugTarget, "runtime", return_value=(Path("host-lldb"), {})),
            patch.object(asyncio, "create_subprocess_exec", return_value=proc),
            self.assertRaisesRegex(XCrossDeviceError, "超时"),
        ):
            await native.execute_lldb(native.DebugTarget(), [], timeout=0.01)
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()

    @staticmethod
    def fake_dvt(pc):
        context = AsyncMock()
        context.__aenter__.return_value = pc
        return patch.dict(sys.modules, {
            "pymobiledevice3.services.dvt.instruments.dvt_provider": SimpleNamespace(
                DvtProvider=Mock(return_value=AsyncMock())
            ),
            "pymobiledevice3.services.dvt.instruments.process_control": SimpleNamespace(
                ProcessControl=Mock(return_value=context)
            ),
        })

    async def test_debugger_reuses_a_pid_and_resumes_only_its_own_failed_launch(self):
        for pid, foreground in ((0, False), (77, False), (0, True), (77, True)):
            pc = AsyncMock()
            pc.process_identifier_for_bundle_identifier.side_effect = [pid, 77]
            pc.launch.return_value = 77
            pc.is_debuggable.return_value = True
            with self.fake_dvt(pc), self.assertRaisesRegex(RuntimeError, "failed"):
                async with bridge._debug_pid(None, "org.example.app", ["-test"], foreground=foreground) as attached:
                    self.assertEqual(attached, 77)
                    raise RuntimeError("failed")
            if pid:
                if foreground:
                    pc.launch.assert_awaited_once_with(
                        bundle_id="org.example.app", arguments=[], kill_existing=False, start_suspended=False
                    )
                else:
                    pc.launch.assert_not_called()
                pc.resume.assert_not_called()
            else:
                pc.launch.assert_awaited_once_with(
                    bundle_id="org.example.app", arguments=["-test"], kill_existing=False, start_suspended=True
                )
                pc.resume.assert_awaited_once_with(77)

    async def test_foreground_refuses_changed_pid_and_non_debuggable_process(self):
        for debuggable in (True, False):
            pc = AsyncMock()
            pc.process_identifier_for_bundle_identifier.return_value = 77
            pc.is_debuggable.return_value = debuggable
            pc.launch.return_value = 99
            with self.fake_dvt(pc), self.assertRaises(XCrossDeviceError):
                async with bridge._debug_pid(None, "org.example.app", None, foreground=True):
                    self.fail("Must not attach")
            self.assertEqual(pc.launch.await_count, int(debuggable))
            pc.resume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
