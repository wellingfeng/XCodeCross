"""Integration boundaries for xcross debug. Never start a signing tool or use USB."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/xcross-deploy"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/xcross-pack"))

from xcross_core.profile import load_profile
from xcross_device import debug_build, debug_cli
from xcross_device.debug_config import load_config, parser
from xcross_device.errors import XCrossDeviceError
from xcross_pack import run_rcodesign

ROOT = Path(__file__).resolve().parents[1]


class DebugCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "配置 01"
        self.home.mkdir()
        self.config = self.home / "test.local.json"

    def opts(self, data, *args):
        self.config.write_text(json.dumps(data), encoding="utf-8-sig")
        return load_config(parser().parse_args([*args, "--config", str(self.config)]))

    def command(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = debug_cli.main([*args, "--json"])
        result = json.loads(out.getvalue())
        self.assertEqual(result["exit_code"], rc)
        self.assertEqual(result["ok"], rc == 0)
        return result

    def test_paths_and_source_roots_are_independent(self):
        with patch.dict(os.environ, XCROSS_TEST_ROOT=str(self.home)):
            config = self.opts({
                "project": "project/Game.uproject", "engine_root": "engine",
                "ipa": "$XCROSS_TEST_ROOT/CI/App.ipa", "binary": "old",
                "source_map": {"/ci/eng": "eng", "/ci/app": "src"},
                "build_command": ["{python}", "tool.py", "{project}", "--to={binary}"],
                "allow_team_suffix": True,
            }, "plan", "--no-allow-team-suffix", "--binary", "new dir/Game",
               "--source-map", "/ci/app", "current")
        self.assertEqual(config["project"], self.home / "project/Game.uproject")
        self.assertEqual(config["engine_root"], self.home / "engine")
        self.assertEqual(config["ipa"], self.home / "CI/App.ipa")
        self.assertEqual(config["binary"], Path.cwd() / "new dir/Game")
        self.assertEqual(config["source_map"], {"/ci/eng": self.home / "eng", "/ci/app": Path.cwd() / "current"})
        self.assertFalse(config["allow_team_suffix"])
        self.assertEqual(config["build_command"], [
            sys.executable, "tool.py", str(config["project"]), "--to=" + str(config["binary"])
        ])

    def test_invalid_configs_fail_before_running_anything(self):
        for data in (
            {"unknown": 1}, {"binary": {}}, {"build_number": 0}, {"timeout": 0},
            {"allow_team_suffix": 1}, {"timeout": float("nan")}, {"source_map": []},
            {"resources": [{}]}, {"fetch_command": "tool input"}, {"build_command": []},
            {"build_command": ["tool", "{ipa}"]}, {"build_command": ["tool"], "build_args": ["ignored"]},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.opts(data, "plan")
        for args in (("attach", "--json"), ("install", "--dry-run"), ("build", "--frameworks-only"),
                     ("check", "--foreground"), ("offline", "--foreground")):
            with self.assertRaises(ValueError):
                self.opts({}, *args)

    def test_foreground_is_an_explicit_live_debug_option(self):
        for action in ("smoke", "attach"):
            self.assertFalse(self.opts({}, action).get("foreground", False))
            self.assertTrue(self.opts({}, action, "--foreground")["foreground"])

    def test_literal_placeholders_in_all_argument_lists(self):
        words = ["{{root}}", "value={{ipa}}", "{{unknown}}", "--to={ipa}", '{"a":{"b":"{{project}}"}}']
        expected = ["{root}", "value={ipa}", "{unknown}", "--to=" + str(self.home / "a.ipa"),
                    '{"a":{"b":"{project}"}}']
        for name in ("fetch_command", "build_command", "build_args", "launch_args"):
            with self.subTest(name=name):
                config = self.opts({"ipa": "a.ipa", name: words}, "plan")
                self.assertEqual(config[name], expected)

    def test_literal_path_token_does_not_expand_known_values(self):
        config = self.opts({"ipa": "input.ipa", "launch_args": ["{{ipa}}:{ipa}"]}, "plan")
        self.assertEqual(config["launch_args"], ["{ipa}:" + str(self.home / "input.ipa")])

    def test_fetch_is_explicit_and_respects_argv(self):
        path = "pkg 空 格 & shell.ipa"
        self.opts({
            "ipa": path,
            "fetch_command": [
                "{python}", "-c", "import pathlib,sys;print(123);pathlib.Path(sys.argv[1]).write_bytes(b'OK')",
                "{ipa}",
            ],
        }, "plan")
        result = self.command("plan", "--config", str(self.config))
        self.assertTrue(result["data"]["fetch_command"])
        self.assertFalse((self.home / path).exists())
        self.assertTrue(self.command("fetch", "--config", str(self.config))["ok"])
        self.assertEqual((self.home / path).read_bytes(), b"OK")

    def test_command_requires_declared_product_and_preserves_failure(self):
        for code, error in (("pass", "找不到 binary"), ("raise SystemExit(7)", "退出码 7")):
            self.opts({"binary": "Game", "build_command": ["{python}", "-c", code]}, "build")
            self.assertIn(error, self.command("build", "--config", str(self.config))["error"])

    def test_native_project_requests_symbols_and_keeps_input_ipa(self):
        config = self.opts({
            "project": "workspace/Example.xcworkspace", "llvm_bin": "my tools", "ipa": "ci.ipa",
            "profile": "profiles/test.json", "build_ipa": "fresh.ipa", "build_args": ["FOO=YES"],
        }, "build")
        cmd, env = debug_build.build_command(config)
        self.assertIn("-workspace", cmd)
        self.assertIn("GCC_GENERATE_DEBUGGING_SYMBOLS=YES", cmd)
        self.assertIn("--no-sign", cmd)
        self.assertEqual(cmd[cmd.index("--ipa-out") + 1], str(self.home / "fresh.ipa"))
        self.assertNotIn(str(config["ipa"]), cmd)
        self.assertEqual(cmd[-1], "FOO=YES")
        self.assertEqual(env["XCROSS_PROFILE"], str(self.home / "profiles/test.json"))
        self.assertEqual(env["XCROSS_LLVM_BIN"], str(self.home / "my tools"))
        config["build_ipa"] = config["ipa"]
        with self.assertRaises(ValueError):
            debug_build.run_step("build", config, True)

    def test_external_package_build_never_retargets_outputs(self):
        config = self.opts({
            "project": "Test.xcodeproj", "engine_root": "UE", "ipa": "original.ipa",
            "profile": "profile.json",
        }, "build")
        cmd, env = debug_build.build_command(config)
        self.assertIn("--no-pack", cmd)
        self.assertEqual(cmd[cmd.index("--ue-root") + 1], str(self.home / "UE"))
        self.assertEqual(env["XCROSS_PROFILE"], str(self.home / "profile.json"))
        for extra in (["--ipa-out", "original.ipa"], ["--ipa-out=original.ipa"], ["--plan-out=x.json"]):
            with self.assertRaises(ValueError):
                debug_build.build_command({**config, "build_args": extra})

    def test_profile_round_trip_and_explicit_selection(self):
        directory = self.home / "profiles" / "active"
        directory.mkdir(parents=True)
        profile = directory / "profile.json"
        profile.write_text('{"name": "display-name"}', encoding="utf-8")
        selected = load_profile(str(profile), xcross_root=self.home)
        self.assertEqual(selected.source, profile.resolve())
        self.assertEqual(load_profile("legacy-sdks", self.home).profile_dir, self.home.resolve() / "sdks")
        with self.assertRaises(FileNotFoundError):
            load_profile("missing-profile", self.home)

    def test_build_refuses_indirect_aliases_before_execution(self):
        (self.home / "folder").mkdir()
        original = self.home / "input.ipa"
        original.write_bytes(b"original")
        (self.home / "link.ipa").hardlink_to(original)
        with patch.object(subprocess, "run") as run:
            for output in ("folder/../input.ipa", "link.ipa"):
                config = self.opts({
                    "build_ipa": output, "ipa": "input.ipa", "build_command": ["{python}", "other.py"],
                }, "build")
                with self.assertRaises(ValueError):
                    debug_build.run_step("build", config, True)
            run.assert_not_called()

    def test_incremental_output_is_explicit(self):
        (self.home / "existing.ipa").write_bytes(b"old")
        self.opts({"ipa": "existing.ipa", "fetch_command": ["{python}", "-c", "pass"]}, "plan")
        result = self.command("fetch", "--config", str(self.config))
        self.assertEqual(result["data"]["unchanged_outputs"], ["ipa"])

    def test_resource_preview_without_usb(self):
        (self.home / "one.pak").write_bytes(b"pak")
        self.opts({
            "bundle_id": "dev.example.debug",
            "resources": [{"source": "*.pak", "destination": "Documents/Data/"}],
        }, "resources")
        with patch.object(debug_cli, "select_usb", side_effect=AssertionError):
            result = self.command("resources", "--config", str(self.config), "--dry-run")
        self.assertEqual(result["data"]["destinations"], ["Documents/Data/one.pak"])
        self.assertEqual(result["data"]["total_bytes"], 3)

    def test_signing_handoff_is_not_installation(self):
        exe = self.home / "Signing Tool.exe"
        ipa = self.home / "Sign Me.ipa"
        exe.touch()
        ipa.touch()
        with patch.object(subprocess, "Popen") as launch:
            result = self.command("sideloadly", "--output", str(ipa), "--sideloadly", str(exe))
        launch.assert_called_once_with([str(exe), str(ipa)], cwd=self.home)
        self.assertEqual(result["data"]["state"], "waiting_for_user")

    def test_sideloadly_cli_package_precedes_old_or_missing_config_output(self):
        exe = self.home / "Tool.exe"
        cli_ipa = self.home / "chosen.ipa"
        output = self.home / "older.ipa"
        exe.touch()
        cli_ipa.touch()
        self.opts({"sideloadly": exe.name, "output": output.name, "ipa": "original.ipa"}, "plan")
        with patch.object(subprocess, "Popen") as launch:
            for present in (False, True):
                if present:
                    output.touch()
                result = self.command("sideloadly", "--config", str(self.config), "--ipa", str(cli_ipa))
                self.assertTrue(result["ok"], result)
                launch.assert_called_with([str(exe), str(cli_ipa)], cwd=exe.parent)
            for flags in ([], ["--ipa", str(cli_ipa), "--output", str(output)]):
                self.command("sideloadly", "--config", str(self.config), *flags)
                launch.assert_called_with([str(exe), str(output)], cwd=exe.parent)

    def test_install_explicit_ipa_and_missing_or_present_version(self):
        self.opts({"signed_ipa": "old.ipa", "ipa": "original.ipa"}, "plan")
        app = {"bundle_id": "org.example.app", "executable": "App", "debuggable": True,
               "installed": True, "path": "/App.app", "build": ""}
        with (
            patch.object(debug_cli, "select_usb", return_value="device"),
            patch.object(debug_cli, "inspect_ipa_or_app", return_value=app) as inspect,
            patch.object(debug_cli, "install_app") as install,
            patch.object(debug_cli, "app_debug_status", return_value=app) as status,
        ):
            for extra, expected in (
                (["--ipa", "new.ipa"], Path.cwd() / "new.ipa"),
                ([], self.home / "old.ipa"),
                (["--ipa", "new.ipa", "--signed-ipa", "signed.ipa"], Path.cwd() / "signed.ipa"),
            ):
                result = self.command("install", "--config", str(self.config), *extra)
                self.assertTrue(result["ok"], result)
                inspect.assert_called_with(expected, target_udid="device")
                install.assert_awaited_with(expected, udid="device", verify=False, clean=False)
                status.assert_awaited_with("org.example.app", "device", executable="App", build=None)
            app["build"] = "19"
            self.command("install", "--ipa", "new.ipa")
            status.assert_awaited_with("org.example.app", "device", executable="App", build="19")

    def test_install_only_matches_uuid_of_arm64_device_executable(self):
        image = {"uuid": "ID", "platform": "iphoneos", "filetype": 2, "arch": "arm64", "encrypted": False}
        info = {"bundle_id": "org.example.app", "debuggable": True, "executable": "App", "build": "42",
                "macho": [], "installed": True, "path": "/App.app"}
        with (
            patch.object(debug_cli, "select_usb", return_value="device"),
            patch.object(debug_cli, "inspect_ipa_or_app", return_value=info),
            patch.object(debug_cli, "validate_symbols", return_value={"uuid": "ID"}),
            patch.object(debug_cli, "install_app") as install,
            patch.object(debug_cli, "app_debug_status", return_value=info),
        ):
            for wrong in ({"arch": "x86_64"}, {"filetype": 6}, {"platform": "iphonesimulator"}):
                with self.subTest(wrong=wrong):
                    info["macho"] = [{**image, "uuid": "OTHER"}, {**image, **wrong}]
                    result = self.command("install", "--ipa", "game.ipa", "--binary", "Game")
                    self.assertFalse(result["ok"])
                    self.assertIn("UUID", result["error"])
                    install.assert_not_awaited()
            info["macho"] = [{**image, "arch": "x86_64", "uuid": "OTHER"}, image]
            self.assertTrue(self.command("install", "--ipa", "game.ipa", "--binary", "Game")["ok"])
            install.assert_awaited_once()

    def test_signing_failure_does_not_echo_credentials(self):
        log = io.StringIO()
        value = "unit-test-only"
        failure = subprocess.CalledProcessError(1, ["sign", "--p12-password", value])
        with (
            patch.object(subprocess, "run", side_effect=failure),
            contextlib.redirect_stdout(log),
            self.assertRaises(RuntimeError) as raised,
        ):
            run_rcodesign(self.home / "tool", self.home / "Sample.app", self.home / "sample.p12",
                          None, value, [], None, False)
        self.assertNotIn(value, log.getvalue() + str(raised.exception))

    def test_failed_lldb_json_omits_application_output(self):
        result = {"returncode": 1, "stdout_tail": "private source line", "dump_path": "debug.log"}
        with (
            patch.object(debug_cli, "_target", return_value=(None, "ID")),
            patch.object(debug_cli, "offline_commands", return_value=[]),
            patch.object(debug_cli, "execute_lldb", return_value=result),
        ):
            report = self.command("offline", "--binary", "bin", "--break", "Test")
        self.assertFalse(report["ok"])
        self.assertNotIn("private source line", str(report))
        self.assertEqual(report["details"]["dump_path"], "debug.log")

    def test_install_rejects_non_debuggable_and_mismatched_binaries(self):
        info = {"issues": [], "warnings": [], "bundle_id": "dev.example.app", "macho": [], "debuggable": False}
        with (
            patch.object(debug_cli, "select_usb", new=AsyncMock(return_value="device")),
            patch.object(debug_cli, "inspect_ipa_or_app", return_value=info),
            patch.object(debug_cli, "validate_symbols", return_value={"uuid": "ABC"}),
            patch.object(debug_cli, "install_app") as install,
        ):
            self.assertEqual(self.command("install", "--ipa", "app.ipa")["exit_code"], 13)
            info["debuggable"] = True
            info.update(build="31", executable="Example")
            self.assertFalse(self.command("install", "--ipa", "app.ipa", "--build-number", "32")["ok"])
            self.assertFalse(self.command("install", "--ipa", "app.ipa", "--executable", "Other")["ok"])
            self.assertFalse(self.command("install", "--ipa", "app.ipa", "--binary", "bin")["ok"])
            self.assertFalse(self.command("install", "--ipa", "app.ipa", "--bundle-id", "wrong")["ok"])
            install.assert_not_called()

    def test_xcross_front_door_without_device_dependencies(self):
        proc = subprocess.run([
            sys.executable, "-S", str(ROOT / "tools/xcross-cli/xcross.py"), "debug", "plan",
            "--binary", "dummy", "--json",
        ], env={**os.environ, "PYTHONUTF8": "1"}, capture_output=True, encoding="utf-8")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["command"], "debug plan")

    def test_older_dsymutil_only_retries_for_specific_linker_error(self):
        (self.home / "tool").touch()
        def invoke(text):
            result = subprocess.CompletedProcess([], 1, text)
            with (
                patch.object(debug_build, "validate_symbols", return_value={"uuid": "ABC"}),
                patch.object(subprocess, "check_output", return_value="--linker --verify-dwarf"),
                patch.object(subprocess, "run", return_value=result) as run,
                self.assertRaises(XCrossDeviceError),
            ):
                debug_build.make_symbols(self.home / "bin", self.home / "symbols", self.home / "tool")
            return run.call_args_list
        calls = invoke("invalid DWARF linker type 'parallel', expected 'llvm'")
        self.assertEqual(len(calls), 2)
        self.assertIn("llvm", calls[1].args[0])
        self.assertIn("--verify-dwarf=output", calls[1].args[0])
        self.assertEqual(len(invoke("DWARF verification failed")), 1)

    def test_dsymutil_missing_path_and_dangling_destination_are_diagnosed_before_launch(self):
        tool = self.home / "not-here.exe"
        with patch.object(debug_build, "validate_symbols"), patch.object(subprocess, "check_output") as start:
            result = self.command("symbols", "--binary", "App", "--dsymutil", str(tool))
            self.assertFalse(result["ok"])
            self.assertIn(str(tool), result["error"])
            tool.touch()
            with patch.object(Path, "is_symlink", return_value=True), self.assertRaises(FileExistsError):
                debug_build.make_symbols(self.home / "App", self.home / "dangling.dSYM", tool)
            start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
