#!/usr/bin/env python3
"""End-to-end verification of the XCodeCross Windows NSIS installer.

Runs a silent install into a path containing spaces, verifies that the installer
automatically executed Register-XCodeCross.bat, checks toolchain / SDK / Python /
IDE health, runs silent uninstall, and restores the pre-test HKCU registry values
and user PATH from a snapshot so existing associations on a developer machine are
left untouched.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.request
import winreg
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

FULL_KEYS = [
    r"Software\Classes\XCodeCross.Project",
    r"Software\Classes\XCodeCross.Source",
    r"Software\Classes\XCodeCross.Profiler",
    r"Software\Classes\XCodeCross.Bundle",
    r"Software\Classes\xcross",
    r"Software\Classes\Applications\xcross-ide.cmd",
    r"Software\Classes\Directory\shell\XCodeCrossIDE",
    r"Software\Classes\Directory\shell\XCodeCrossIDEAny",
    r"Software\Classes\Directory\Background\shell\XCodeCrossIDE",
    r"Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross",
    r"Software\XCodeCross",
]

EXT_KEYS = [
    ".pbxproj", ".xcworkspacedata", ".xcscheme", ".xcconfig", ".storyboard", ".xib",
    ".entitlements", ".mobileprovision", ".xcfilelist", ".xcstrings", ".plist", ".ipa",
    ".metallib", ".xcross-proj", ".metal", ".m", ".mm", ".swift", ".modulemap", ".ips",
    ".crash", ".wpaProfile", ".ktrace", ".speedscope", ".xcross-profile", ".perfetto",
    ".folded", ".xcodeproj", ".xcworkspace", ".xcassets", ".dSYM", ".trace", ".gputrace",
    ".xcresult", ".xcframework",
]

PROGIDS = ["XCodeCross.Project", "XCodeCross.Source", "XCodeCross.Profiler", "XCodeCross.Bundle"]
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\XCodeCross"
HKCU_ROOT_KEY = r"Software\XCodeCross"

REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def log(msg: str) -> None:
    print(f"[VERIFY] {msg}", flush=True)


def _encode_data(data):
    if isinstance(data, bytes):
        return {"__bytes__": base64.b64encode(data).decode("ascii")}
    return data


def _decode_data(data):
    if isinstance(data, dict) and "__bytes__" in data:
        return base64.b64decode(data["__bytes__"])
    return data


def _read_values(key) -> dict:
    out = {}
    idx = 0
    while True:
        try:
            name, data, rtype = winreg.EnumValue(key, idx)
        except OSError:
            break
        out[name] = [rtype, _encode_data(data)]
        idx += 1
    return out


def _read_tree(subkey: str) -> dict | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            node = {"values": _read_values(key), "subkeys": {}}
            names = []
            idx = 0
            while True:
                try:
                    names.append(winreg.EnumKey(key, idx))
                except OSError:
                    break
                idx += 1
    except FileNotFoundError:
        return None
    for name in names:
        child = _read_tree(subkey + "\\" + name)
        if child is not None:
            node["subkeys"][name] = child
    return node


def _write_tree(subkey: str, node: dict) -> None:
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        for name, (rtype, data) in node.get("values", {}).items():
            val = _decode_data(data)
            try:
                winreg.SetValueEx(key, name, 0, rtype, val)
            except (TypeError, OSError):
                if rtype == winreg.REG_NONE:
                    winreg.SetValueEx(key, name, 0, rtype, b"")
                else:
                    raise
        for subname, child in node.get("subkeys", {}).items():
            child_path = subkey + "\\" + subname
            _write_tree(child_path, child)


def _delete_tree(subkey: str) -> None:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            subkey,
            0,
            winreg.KEY_READ | winreg.KEY_WRITE | winreg.KEY_ENUMERATE_SUB_KEYS,
        ) as key:
            children = []
            idx = 0
            while True:
                try:
                    children.append(winreg.EnumKey(key, idx))
                except OSError:
                    break
                idx += 1
    except FileNotFoundError:
        return
    for child in children:
        _delete_tree(subkey + "\\" + child)
    try:
        winreg.DeleteKeyEx(winreg.HKEY_CURRENT_USER, subkey, winreg.KEY_WOW64_64KEY, 0)
    except AttributeError:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except OSError:
        pass


def _query_default(subkey: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            data, rtype = winreg.QueryValueEx(key, "")
            return [rtype, _encode_data(data)]
    except (FileNotFoundError, OSError):
        return None


def _set_default(subkey: str, val) -> None:
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        if val is None:
            try:
                winreg.DeleteValue(key, "")
            except OSError:
                pass
        else:
            rtype, data = val[0], _decode_data(val[1])
            winreg.SetValueEx(key, "", 0, rtype, data)


def _key_exists(subkey: str) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ):
            return True
    except FileNotFoundError:
        return False


def _read_value(subkey: str, name: str):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            data, rtype = winreg.QueryValueEx(key, name)
            return [rtype, _encode_data(data)]
    except (FileNotFoundError, OSError):
        return None


def _write_value(subkey: str, name: str, val) -> None:
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, name, 0, val[0], _decode_data(val[1]))


def _delete_value(subkey: str, name: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
    except OSError:
        pass


def _notify_shell_async() -> None:
    import threading

    def _shcne() -> None:
        try:
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
        except Exception:
            pass

    def _env() -> None:
        try:
            user32 = ctypes.windll.user32
            result = ctypes.c_void_p(0)
            user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 2000, ctypes.byref(result))
        except Exception:
            pass

    t1 = threading.Thread(target=_shcne, daemon=True)
    t2 = threading.Thread(target=_env, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=0.2)
    t2.join(timeout=0.2)


def take_snapshot() -> dict:
    full = {k: _read_tree(k) for k in FULL_KEYS}
    exts = {}
    for ext in EXT_KEYS:
        sub = "Software\\Classes\\" + ext
        ow = sub + r"\OpenWithProgids"
        ow_vals = {}
        for pid in PROGIDS:
            v = _read_value(ow, pid)
            if v is not None:
                ow_vals[pid] = v
        exts[ext] = {
            "existed": _key_exists(sub),
            "default": _query_default(sub),
            "ow_existed": _key_exists(ow),
            "ow_values": ow_vals,
        }
    path_val = _read_value("Environment", "Path")
    return {"version": 1, "full_keys": full, "exts": exts, "user_path": path_val}


def restore_snapshot(snap: dict) -> None:
    for subkey, tree in snap["full_keys"].items():
        _delete_tree(subkey)
        if tree is not None:
            _write_tree(subkey, tree)

    for ext, info in snap["exts"].items():
        sub = "Software\\Classes\\" + ext
        ow = sub + r"\OpenWithProgids"
        _set_default(sub, info["default"])
        for pid in PROGIDS:
            if pid in info["ow_values"]:
                _write_value(ow, pid, info["ow_values"][pid])
            else:
                _delete_value(ow, pid)
        if not info["ow_existed"] and _key_exists(ow):
            node = _read_tree(ow)
            if node is not None and not node["values"] and not node["subkeys"]:
                _delete_tree(ow)
        if not info["existed"] and _key_exists(sub):
            node = _read_tree(sub)
            if node is not None and not node["subkeys"]:
                remaining = {k: v for k, v in node["values"].items() if k != ""}
                if not remaining:
                    _delete_tree(sub)

    if snap.get("user_path") is not None:
        _write_value("Environment", "Path", snap["user_path"])
    _notify_shell_async()


def _win_long_str(p: str) -> str:
    if p.startswith("\\\\?\\"):
        return p
    return "\\\\?\\" + os.path.normpath(os.path.abspath(p))


def safe_rmtree(path: Path | str) -> None:
    lp = _win_long_str(str(path))
    if not os.path.lexists(lp):
        return
    try:
        st = os.lstat(lp)
    except OSError:
        return
    if (getattr(st, "st_file_attributes", 0) & REPARSE_FLAG) or stat.S_ISLNK(st.st_mode):
        try:
            os.rmdir(lp)
        except OSError:
            try:
                os.unlink(lp)
            except OSError:
                pass
        return
    if not stat.S_ISDIR(st.st_mode):
        try:
            os.chmod(lp, 0o666)
        except OSError:
            pass
        try:
            os.unlink(lp)
        except OSError:
            pass
        return
    try:
        with os.scandir(lp) as it:
            names = [e.name for e in it]
    except OSError:
        names = []
    for name in names:
        safe_rmtree(os.path.join(lp, name))
    try:
        os.rmdir(lp)
    except OSError:
        pass


def _norm_path(p: str) -> str:
    return os.path.normcase(os.path.normpath(p)).rstrip("\\/")


def _path_contains(path_str: str, target: Path) -> bool:
    t = _norm_path(str(target))
    return any(_norm_path(p) == t for p in path_str.split(";") if p.strip())


def _read_path_value() -> str:
    v = _read_value("Environment", "Path")
    return "" if v is None else str(_decode_data(v[1]))


def _read_default_str(subkey: str) -> str:
    v = _query_default(subkey)
    return "" if v is None else str(_decode_data(v[1]))


def _desktop_dir() -> Path:
    buf = ctypes.create_unicode_buffer(260)
    # CSIDL_DESKTOPDIRECTORY = 0x0010
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0 and buf.value:
        return Path(buf.value)
    return Path(os.path.expanduser("~")) / "Desktop"


def kill_process_tree(pid: int | None) -> None:
    if not pid:
        return
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30)


def run_cmd(cmd, timeout: int = 180, cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=str(cwd) if cwd else None,
        env=env,
    )


def assert_step(cond: bool, msg: str, details: str = "") -> None:
    if not cond:
        tail = details[-4000:] if details else ""
        raise AssertionError(f"{msg}\n{tail}" if tail else msg)
    log(f"PASS: {msg}")


def run_silent_uninstall(install_dir: Path, timeout: int = 300) -> None:
    stop_ps1 = install_dir / "installer" / "stop_installed_procs.ps1"
    if stop_ps1.is_file():
        run_cmd(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(stop_ps1),
                "-Root",
                str(install_dir),
            ],
            timeout=60,
        )
    uninstall_exe = install_dir / "uninstall.exe"
    if not uninstall_exe.is_file():
        return
    log(f"Running silent uninstall: {uninstall_exe} /S")
    subprocess.Popen(f'"{uninstall_exe}" /S').wait(timeout=60)

    deadline = time.time() + timeout
    while time.time() < deadline:
        reg_gone = not _key_exists(UNINSTALL_KEY)
        files_gone = not os.path.lexists(str(install_dir / "bin")) and not os.path.lexists(
            str(install_dir / "runtime")
        )
        un_exe_gone = not os.path.lexists(str(uninstall_exe))
        if reg_gone and files_gone and un_exe_gone:
            log("Silent uninstall completed (registry + binaries + uninstaller removed)")
            return
        time.sleep(2)
    raise AssertionError(
        f"Silent uninstall timed out after {timeout}s: reg_gone={not _key_exists(UNINSTALL_KEY)}, "
        f"bin_exists={os.path.lexists(str(install_dir / 'bin'))}, "
        f"uninstall_exe_exists={os.path.lexists(str(uninstall_exe))}"
    )


def verify_after_uninstall(install_dir: Path, desktop_lnk_preexisted: bool) -> None:
    for sub in (
        r"Software\Classes\xcross",
        r"Software\Classes\XCodeCross.Project",
        r"Software\Classes\XCodeCross.Source",
        r"Software\Classes\XCodeCross.Profiler",
        r"Software\Classes\XCodeCross.Bundle",
        r"Software\Classes\Directory\shell\XCodeCrossIDE",
        r"Software\Classes\Directory\shell\XCodeCrossIDEAny",
        r"Software\Classes\Directory\Background\shell\XCodeCrossIDE",
        UNINSTALL_KEY,
        HKCU_ROOT_KEY,
    ):
        assert_step(not _key_exists(sub), f"Uninstall removed HKCU\\{sub}")
    for ext in (".pbxproj", ".xcscheme", ".metal", ".m", ".ips", ".xcodeproj", ".xcworkspace"):
        sub = "Software\\Classes\\" + ext
        val = _read_default_str(sub)
        assert_step("XCodeCross." not in val, f"Uninstall cleared ProgID default on {ext}", val)
    path_now = _read_path_value()
    assert_step(str(install_dir).lower() not in path_now.lower(), "Uninstall removed install dir from user PATH")
    sm_dir = Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "XCodeCross"
    assert_step(not sm_dir.exists(), "Uninstall removed Start Menu folder")
    desk_lnk = _desktop_dir() / "XCodeCross IDE.lnk"
    if not desktop_lnk_preexisted:
        assert_step(not desk_lnk.exists(), "Uninstall removed desktop shortcut")
    for rel in ("bin", "runtime", "toolchain", "tools", "scripts"):
        assert_step(not os.path.lexists(str(install_dir / rel)), f"Uninstall removed {rel}")


def run_smoke_checks(install_dir: Path, work_dir: Path, expect_sdk: bool) -> dict:
    results: dict = {}
    bin_dir = install_dir / "bin"

    required = [
        *[bin_dir / f"{name}.exe" for name in (
            "xcross-driver", "xcross-cc", "xcross-cxx", "xcross-ld", "xcross-libtool",
            "xcross-ar", "xcross-nm", "xcross-strip", "xcross-objdump", "xcross-readobj", "xcross-lipo",
        )],
        bin_dir / "xcross-device.exe",
        bin_dir / "xcross.cmd",
        bin_dir / "xcross-ide.cmd",
        bin_dir / "pymobiledevice3.cmd",
        install_dir / "runtime" / "python" / "python.exe",
        install_dir / "toolchain" / "llvm" / "bin" / "clang.exe",
        install_dir / "toolchain" / "llvm" / "bin" / "lldb.exe",
        install_dir / "toolchain" / "rcodesign" / "rcodesign.exe",
        install_dir / "toolchain" / "plumesign" / "plumesign.exe",
        install_dir / "toolchain" / "7zip" / "7z.exe",
        install_dir / "tools" / "xcross-ide" / "bin" / "xcross-ide-host.exe",
        install_dir / "tools" / "xcross-ide" / "assets" / "xcross-ide.ico",
        install_dir / "tools" / "xcross-cli" / "xcross_sim_cli.py",
        install_dir / "tools" / "xcross-deploy" / "xcross_device" / "instruments" / "gpu_catalog_data.json.gz",
        install_dir / "installer" / "post_install.py",
        install_dir / "Register-XCodeCross.bat",
        install_dir / "profiles",
    ]
    missing = [str(p) for p in required if p.name != "profiles" and not p.is_file()]
    assert_step(not missing, "All required installed files exist", "\n".join(missing))
    assert_step(os.path.lexists(str(install_dir / "profiles")), "profiles directory exists")

    env = dict(os.environ, XCROSS_ROOT=str(install_dir), PYTHONUTF8="1")

    rc_cmd = install_dir / "toolchain" / "rcodesign" / "rcodesign.exe"
    for label, cmd in (
        ("clang --version", [str(install_dir / "toolchain" / "llvm" / "bin" / "clang.exe"), "--version"]),
        ("lldb --version", [str(install_dir / "toolchain" / "llvm" / "bin" / "lldb.exe"), "--version"]),
        ("rcodesign --version", [str(rc_cmd), "--version"]),
        ("plumesign -V", [str(install_dir / "toolchain" / "plumesign" / "plumesign.exe"), "-V"]),
    ):
        r = run_cmd(cmd, timeout=60, env=env)
        assert_step(r.returncode == 0 and bool(r.stdout.strip()), f"{label} runs", r.stdout + r.stderr)
        results[label] = r.stdout.strip().splitlines()[0]

    py = str(install_dir / "runtime" / "python" / "python.exe")
    imp_code = (
        "import lldb, pymobiledevice3, PIL, paramiko, cryptography, pykdebugparser, win32api; "
        "d = lldb.SBDebugger.Create(); print('IMPORT_OK', d is not None)"
    )
    r = run_cmd([py, "-c", imp_code], timeout=90, env=env)
    assert_step(r.returncode == 0 and "IMPORT_OK True" in r.stdout, "Bundled Python imports lldb + runtime deps", r.stdout + r.stderr)

    r = run_cmd([py, "-X", "utf8", "-m", "pymobiledevice3", "--help"], timeout=60, env=env)
    assert_step(r.returncode == 0, "python -m pymobiledevice3 --help works", r.stdout + r.stderr)
    r = run_cmd(f'cmd.exe /c ""{bin_dir / "pymobiledevice3.cmd"}" --help"', timeout=60, env=env)
    assert_step(r.returncode == 0, "bin\\pymobiledevice3.cmd --help works", r.stdout + r.stderr)

    smoke_src = work_dir / "smoke-src"
    smoke_src.mkdir(parents=True, exist_ok=True)
    hello_c = smoke_src / "hello.c"
    hello_c.write_text("int main(void) { return 42; }\nint xcross_add(int a, int b) { return a + b; }\n", encoding="ascii")

    if expect_sdk:
        r = run_cmd([str(bin_dir / "xcross-driver.exe"), "doctor"], timeout=120, cwd=work_dir, env=env)
        assert_step(r.returncode == 0, "xcross-driver doctor passes with SDK", r.stdout + r.stderr)

        r = run_cmd(f'cmd.exe /c ""{bin_dir / "xcross.cmd"}" doctor --json"', timeout=180, cwd=work_dir, env=env)
        out = r.stdout
        s_idx, e_idx = out.find("{"), out.rfind("}")
        assert_step(s_idx >= 0 and e_idx > s_idx, "xcross doctor --json emits JSON", out + r.stderr)
        data = json.loads(out[s_idx:e_idx + 1])
        assert_step(data.get("ok") is True, "xcross doctor --json reports ok=true", json.dumps(data, indent=2)[:3000])
        results["doctor_ok"] = True

        cc = str(bin_dir / "xcross-cc.exe")
        ios_out = smoke_src / "hello_ios"
        r = run_cmd([cc, "-arch", "arm64", "-miphoneos-version-min=15.0", str(hello_c), "-o", str(ios_out)], timeout=120, cwd=work_dir, env=env)
        assert_step(r.returncode == 0 and ios_out.is_file(), "Cross-compile iOS arm64 executable", r.stdout + r.stderr)

        sim_out = smoke_src / "hello_sim"
        r = run_cmd([cc, "-arch", "arm64", "-mios-simulator-version-min=15.0", str(hello_c), "-o", str(sim_out)], timeout=120, cwd=work_dir, env=env)
        assert_step(r.returncode == 0 and sim_out.is_file(), "Cross-compile iOS Simulator arm64 executable", r.stdout + r.stderr)

        uni_out = smoke_src / "hello_uni"
        r = run_cmd([cc, "-arch", "arm64", "-arch", "x86_64", "-mmacosx-version-min=13.0", str(hello_c), "-o", str(uni_out)], timeout=120, cwd=work_dir, env=env)
        assert_step(r.returncode == 0 and uni_out.is_file(), "Cross-compile macOS Universal binary", r.stdout + r.stderr)

        r = run_cmd([str(bin_dir / "xcross-lipo.exe"), "-info", str(uni_out)], timeout=60, cwd=work_dir, env=env)
        combined = r.stdout + r.stderr
        assert_step(r.returncode == 0 and "arm64" in combined and "x86_64" in combined, "xcross-lipo -info reports arm64 and x86_64", combined)
        results["lipo_info"] = combined.strip()

        r = run_cmd(f'cmd.exe /c ""{bin_dir / "xcross.cmd"}" lipo -info "{uni_out}" --json"', timeout=60, cwd=work_dir, env=env)
        assert_step(r.returncode == 0 and "arm64" in (r.stdout + r.stderr), "xcross lipo CLI wrapper runs", r.stdout + r.stderr)
    else:
        r = run_cmd([str(bin_dir / "xcross-cc.exe"), "-x", "c", "-fsyntax-only", str(hello_c)], timeout=60, cwd=work_dir, env=env)
        assert_step(r.returncode == 0, "Clang syntax check works without bundled SDK", r.stdout + r.stderr)

    return results


def run_registration_checks(install_dir: Path) -> None:
    expected_ide = str(install_dir / "bin" / "xcross-ide.cmd")
    norm_expected = expected_ide.lower().replace("/", "\\")

    for sub in (
        r"Software\Classes\xcross\shell\open\command",
        r"Software\Classes\XCodeCross.Project\shell\open\command",
        r"Software\Classes\XCodeCross.Source\shell\open\command",
        r"Software\Classes\Directory\shell\XCodeCrossIDE\command",
        r"Software\Classes\Directory\Background\shell\XCodeCrossIDE\command",
    ):
        val = _read_default_str(sub)
        norm_val = val.lower().replace("/", "\\")
        assert_step(norm_expected in norm_val, f"Auto-registration set HKCU\\{sub} to installed IDE", val)

    proto_default = _read_default_str(r"Software\Classes\xcross")
    url_proto = _read_value(r"Software\Classes\xcross", "URL Protocol")
    assert_step("URL:" in proto_default and url_proto is not None, "xcross:// URL protocol registered")

    assert_step(_read_default_str(r"Software\Classes\.pbxproj") == "XCodeCross.Project", ".pbxproj default ProgID is XCodeCross.Project")
    assert_step(_read_default_str(r"Software\Classes\.metal") == "XCodeCross.Source", ".metal default ProgID is XCodeCross.Source")
    ow = _read_value(r"Software\Classes\.pbxproj\OpenWithProgids", "XCodeCross.Project")
    assert_step(ow is not None, "OpenWithProgids contains XCodeCross.Project")

    inst_dir_val = _read_value(HKCU_ROOT_KEY, "InstallDir")
    assert_step(inst_dir_val is not None and _norm_path(str(_decode_data(inst_dir_val[1]))) == _norm_path(str(install_dir)), "HKCU Software\\XCodeCross InstallDir recorded")

    path_now = _read_path_value()
    assert_step(_path_contains(path_now, install_dir / "bin"), "User PATH contains installed bin dir")
    assert_step(_path_contains(path_now, install_dir / "toolchain" / "llvm" / "bin"), "User PATH contains installed LLVM bin dir")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_ide_and_check(install_dir: Path, work_dir: Path, port: int | None = None) -> tuple[subprocess.Popen, int]:
    port = port or free_port()
    cmd_path = install_dir / "bin" / "xcross-ide.cmd"
    cmdline = f'cmd.exe /c ""{cmd_path}" --foreground --no-browser --port {port}"'
    env = dict(os.environ, XCROSS_ROOT=str(install_dir), PYTHONUTF8="1")
    log(f"Starting installed IDE server on port {port}: {cmdline}")
    creation = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen(cmdline, cwd=str(work_dir), env=env, creationflags=creation)
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 90
    last_err = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"IDE process exited early with code {proc.returncode}")
        try:
            with urllib.request.urlopen(url + "/api/health", timeout=2) as resp:
                if resp.status == 200:
                    body = resp.read().decode("utf-8", errors="replace")
                    log(f"IDE /api/health returned 200: {body[:200]}")
                    with urllib.request.urlopen(url + "/", timeout=5) as root_resp:
                        html = root_resp.read().decode("utf-8", errors="replace")
                        if "<html" not in html.lower():
                            raise AssertionError("IDE index page did not return HTML")
                    return proc, port
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.5)
    kill_process_tree(proc.pid)
    raise AssertionError(f"IDE server did not become healthy within 90s: {last_err}")


def full_run(args: argparse.Namespace) -> dict:
    installer = Path(args.installer).resolve()
    if not installer.is_file():
        raise FileNotFoundError(f"Installer not found: {installer}")
    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    install_dir = Path(args.install_dir).resolve() if args.install_dir else work_dir / "install dir" / "XCodeCross App"
    snapshot_file = Path(args.snapshot_file).resolve() if args.snapshot_file else work_dir / "verify-state.json"

    log(f"Taking pre-test HKCU and PATH snapshot...")
    snap = take_snapshot()
    desktop_lnk = _desktop_dir() / "XCodeCross IDE.lnk"
    desktop_lnk_preexisted = desktop_lnk.exists()

    state = {
        "snapshot": snap,
        "install_dir": str(install_dir),
        "desktop_lnk_preexisted": desktop_lnk_preexisted,
        "ide_pid": None,
        "port": None,
    }
    snapshot_file.parent.mkdir(parents=True, exist_ok=True)
    snapshot_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    results: dict = {}
    succeeded = False
    keep_running = False
    try:
        log(f"Running silent install into path with spaces: {install_dir}")
        t0 = time.time()
        cmdline = f'"{installer}" /S /D={install_dir}'
        proc = subprocess.Popen(cmdline)
        try:
            rc = proc.wait(timeout=1800)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc.pid)
            raise
        results["install_seconds"] = round(time.time() - t0, 1)
        if rc != 0:
            err_log = install_dir / "install-error.log"
            if err_log.is_file():
                try:
                    log("Captured install-error.log:\n" + err_log.read_text(encoding="utf-8", errors="replace")[-6000:])
                except Exception:
                    pass
        assert_step(rc == 0, f"Silent install exited 0 (took {results['install_seconds']}s)", f"rc={rc}")

        run_registration_checks(install_dir)
        results["smoke"] = run_smoke_checks(install_dir, work_dir, args.expect_sdk)

        if not args.skip_ide_http:
            ide_proc, port = start_ide_and_check(install_dir, work_dir)
            state["ide_pid"] = ide_proc.pid
            state["port"] = port
            snapshot_file.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            results["ide_health_url"] = f"http://127.0.0.1:{port}/api/health"
            results["ide_port"] = port

        if args.keep_install:
            keep_running = True
            results["kept_install"] = True
            results["kept_install_dir"] = str(install_dir)
            results["kept_snapshot_file"] = str(snapshot_file)
            log(f"Keeping installation for interactive inspection: {install_dir}")
            if state["ide_pid"]:
                log(f"IDE server left running at http://127.0.0.1:{state['port']}")
            return results

        if state["ide_pid"]:
            kill_process_tree(state["ide_pid"])
            state["ide_pid"] = None
            time.sleep(2)

        run_silent_uninstall(install_dir)
        verify_after_uninstall(install_dir, desktop_lnk_preexisted)
        results["uninstall_verified"] = True
        succeeded = True
        return results
    finally:
        if not keep_running:
            _final_cleanup(install_dir, desktop_lnk, desktop_lnk_preexisted, state, snap, results, work_dir, succeeded)


def _final_cleanup(install_dir, desktop_lnk, desktop_lnk_preexisted, state, snap, results, work_dir, succeeded) -> None:
    try:
        if state.get("ide_pid"):
            kill_process_tree(state["ide_pid"])
    except Exception:
        pass
    try:
        uninstall_exe = install_dir / "uninstall.exe"
        if uninstall_exe.is_file():
            run_silent_uninstall(install_dir)
    except Exception as exc:
        log(f"WARNING during emergency uninstall: {exc}")
    try:
        restore_snapshot(snap)
        log("Restored pre-test HKCU registry keys and user PATH from snapshot")
    except Exception as exc:
        log(f"ERROR restoring HKCU/PATH snapshot: {exc}")
    try:
        if install_dir.exists():
            safe_rmtree(install_dir)
            log("Removed leftover test install directory via reparse-safe cleanup")
    except Exception as exc:
        log(f"WARNING removing test install dir: {exc}")
    try:
        if desktop_lnk.exists() and not desktop_lnk_preexisted:
            desktop_lnk.unlink()
    except Exception:
        pass
    results["cleaned_up"] = True
    results["full_success"] = succeeded
    result_path = work_dir / "verify-result.json"
    try:
        result_path.write_text(json.dumps(results, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    except Exception:
        pass


def cleanup_only(args: argparse.Namespace) -> None:
    sf = Path(args.snapshot_file).resolve()
    state = json.loads(sf.read_text(encoding="utf-8"))
    install_dir = Path(args.install_dir).resolve() if args.install_dir else Path(state["install_dir"])
    if state.get("ide_pid"):
        kill_process_tree(state["ide_pid"])
    try:
        run_silent_uninstall(install_dir)
    except Exception as exc:
        log(f"Uninstall helper reported: {exc}; continuing with cleanup")
    restore_snapshot(state["snapshot"])
    log("Restored pre-test HKCU registry keys and user PATH from snapshot")
    if install_dir.exists():
        safe_rmtree(install_dir)
        log("Removed remaining test install directory")
    desktop_lnk = _desktop_dir() / "XCodeCross IDE.lnk"
    if desktop_lnk.exists() and not state.get("desktop_lnk_preexisted", False):
        desktop_lnk.unlink()
    log("Cleanup complete")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Verify XCodeCross Windows NSIS installer end-to-end")
    ap.add_argument("--installer", default=None, help="Path to setup .exe")
    ap.add_argument("--work-dir", default=str(REPO_ROOT / "build" / "installer-verify"))
    ap.add_argument("--install-dir", default=None, help="Override install directory (default has spaces)")
    ap.add_argument("--expect-sdk", dest="expect_sdk", action="store_true", default=True)
    ap.add_argument("--no-expect-sdk", dest="expect_sdk", action="store_false")
    ap.add_argument("--keep-install", action="store_true", help="Leave installed files and IDE server running for manual/browser checks")
    ap.add_argument("--cleanup-only", action="store_true", help="Uninstall and restore snapshot saved by --keep-install")
    ap.add_argument("--snapshot-file", default=None)
    ap.add_argument("--skip-ide-http", action="store_true")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.cleanup_only:
            if not args.snapshot_file:
                raise RuntimeError("--cleanup-only requires --snapshot-file")
            cleanup_only(args)
            return 0
        if not args.installer:
            raise RuntimeError("--installer is required")
        res = full_run(args)
        print("VERIFY_OK " + json.dumps(res, ensure_ascii=False, default=str)[:2000], flush=True)
        return 0
    except Exception as exc:
        print(f"[VERIFY-FAIL] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
