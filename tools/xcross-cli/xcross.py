#!/usr/bin/env python3
"""
XCodeCross Unified AI-First CLI (`xcross`)

Single, predictable command facade over all XCodeCross native Windows Apple
cross-compilation capabilities, designed for AI agents and automation:
  - xcross doctor      : Check toolchain, active Xcode profile, SDKs, rcodesign, USB devices
  - xcross build       : Build any .xcodeproj / .xcworkspace (BuildPlan IR -> Ninja -> .app/.ipa/.dmg)
  - xcross lipo        : Create/inspect/thin Universal Mach-O & static archive (.a)
  - xcross pack        : Package .app/.ipa/.dmg/.icns from binaries or bundles
  - xcross sign        : Standalone inside-out sign, IPA resign, verify, inspect, Apple Notary staple
  - xcross install     : Deploy & verify on USB iOS device, Mac iOS Simulator lanes, Mac .dmg/.app, TigerVNC snap
  - xcross debug       : Build, stage, validate and debug an iOS app from Windows
  - xcross instruments : Record iPhone metrics and symbolicated call stacks on Windows
  - xcross device      : Expose the Python USB bridge without requiring the Rust device binary
  - xcross xcode       : Versioned Xcode Profile lifecycle (list/pull/extract-xip/verify/canary/use/rules)

Supports `--json` across subcommands for zero-hallucination machine-readable parsing.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

# Resolve XCROSS_ROOT reliably regardless of current working directory
_THIS_FILE = Path(__file__).resolve()
_DEFAULT_ROOT = _THIS_FILE.parents[2]
XCROSS_ROOT = Path(os.environ.get("XCROSS_ROOT") or _DEFAULT_ROOT).resolve()

_TOOLS_DIR = XCROSS_ROOT / "tools"
_PACK_DIR = _TOOLS_DIR / "xcross-pack"
_DEPLOY_DIR = _TOOLS_DIR / "xcross-deploy"
for _p in (str(_THIS_FILE.parent), str(_TOOLS_DIR), str(_PACK_DIR), str(_DEPLOY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from xcross_core.profile import list_profiles, load_profile  # noqa: E402
from xcross_dmg import create_udzo_dmg_from_dir  # noqa: E402
from xcross_icns import generate_icns  # noqa: E402
from xcross_pack import (  # noqa: E402
    build_entitlements_from_profile,
    create_ipa_streaming,
    detect_macho_platform,
    find_rcodesign,
    is_macho_file,
    notarize_and_staple,
    parse_mobileprovision,
    run_rcodesign,
    sign_app_bundle_nested,
)

PROTECTED_SIM_UDIDS = {"9F85E5B9-C9B8-47F5-87A3-B6164FD8D5CB"}
DEFAULT_MAC_TMP_BASE = "~/Desktop/XCodeCross/tmp"


def _deploy_cmd() -> list[str]:
    from xcross_core.python_runtime import find_runtime_python

    return [str(find_runtime_python(XCROSS_ROOT)), str(_DEPLOY_DIR / "xcross_deploy.py")]


def _device_cmd() -> list[str]:
    dev_bin = XCROSS_ROOT / "bin" / "xcross-device.exe"
    return [str(dev_bin)] if dev_bin.exists() else _deploy_cmd()


def _emit(payload: dict[str, Any], as_json: bool) -> int:
    ok = bool(payload.get("ok", False))
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        status = "OK" if ok else "FAIL"
        cmd_name = payload.get("command", "xcross")
        print(f"[{status}] {cmd_name} ({payload.get('duration_sec', 0)}s)")
        for k, v in payload.items():
            if k in ("ok", "command", "duration_sec", "stdout", "stderr", "raw"):
                continue
            if isinstance(v, (dict, list)):
                print(f"  {k}: {json.dumps(v, ensure_ascii=False)}")
            elif v is not None and v != "":
                print(f"  {k}: {v}")
        if not ok:
            if payload.get("stderr"):
                print("--- stderr (tail) ---", file=sys.stderr)
                print(str(payload["stderr"])[-2000:], file=sys.stderr)
            elif payload.get("stdout"):
                print("--- stdout (tail) ---", file=sys.stderr)
                print(str(payload["stdout"])[-2000:], file=sys.stderr)
    return 0 if ok else int(payload.get("returncode") or 1)


def _run_proc(
    cmd: list[str],
    *,
    capture: bool = False,
    cwd: Path | None = None,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ)
    run_env.setdefault("XCROSS_ROOT", str(XCROSS_ROOT))
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    if env:
        run_env.update(env)
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=run_env,
        input=stdin_text,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _ssh_run(host: str, script: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    """Run a bash script on Mac via ssh stdin using strict LF bytes (avoids Windows CRLF breaking bash)."""
    cmd = [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        host,
        "/bin/bash -s",
    ]
    lf_bytes = script.replace("\r\n", "\n").encode("utf-8")
    p = subprocess.run(
        cmd,
        input=lf_bytes,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    return subprocess.CompletedProcess(
        args=p.args,
        returncode=p.returncode,
        stdout=(p.stdout or b"").decode("utf-8", errors="replace"),
        stderr=(p.stderr or b"").decode("utf-8", errors="replace"),
    )


def _scp_upload(local_path: Path, host: str, remote_path: str, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    cmd = ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
    if local_path.is_dir():
        cmd.append("-r")
    cmd.extend([str(local_path), f"{host}:{remote_path}"])
    return _run_proc(cmd, capture=True, timeout=timeout)


def _tail(text: str | None, limit: int = 3000) -> str:
    if not text:
        return ""
    return text[-limit:]


@contextlib.contextmanager
def _capture_stdout_if(enabled: bool):
    """Ensure --json mode never leaks library print() lines into stdout."""
    buf = io.StringIO()
    if enabled:
        with contextlib.redirect_stdout(buf):
            yield buf
    else:
        yield buf


# ---------------------------------------------------------------------------
# 1. doctor
# ---------------------------------------------------------------------------
def cmd_doctor(args: argparse.Namespace) -> int:
    t0 = time.time()
    driver = XCROSS_ROOT / "bin" / "xcross-driver.exe"
    dcmd = [str(driver), "doctor"]
    if args.profile:
        dcmd.extend(["--profile", args.profile])
    proc = _run_proc(dcmd, capture=True, timeout=60)

    profile_info: dict[str, Any] = {}
    profile_err: str | None = None
    try:
        prof = load_profile(args.profile, xcross_root=XCROSS_ROOT)
        profile_info = {
            "name": prof.name,
            "xcode_version": prof.xcode_version,
            "xcode_build": prof.xcode_build,
            "dt_xcode": prof.dt_xcode,
            "dt_xcode_build": prof.dt_xcode_build,
            "root": str(prof.profile_dir),
            "darwin_rt_dir": str(prof.darwin_rt_dir),
            "sdks": {
                k: {"path": str(v.path), "version": v.version, "exists": v.exists()}
                for k, v in prof.sdks.items()
            },
        }
    except Exception as exc:
        profile_err = str(exc)

    try:
        rcodesign_path = str(find_rcodesign(None))
    except Exception as exc:
        rcodesign_path = f"MISSING: {exc}"

    _, prof_jsons = list_profiles(XCROSS_ROOT)
    profiles_available = [p.parent.name for p in prof_jsons]
    rules_path = XCROSS_ROOT / "rules" / "apple-flags.json"

    usb_devices: Any = None
    if args.check_usb:
        dp = _run_proc([*_device_cmd(), "--json", "devices"], capture=True, timeout=20)
        try:
            usb_devices = json.loads(dp.stdout) if dp.stdout.strip() else {"rc": dp.returncode}
        except Exception:
            usb_devices = {"rc": dp.returncode, "stdout": _tail(dp.stdout, 500), "stderr": _tail(dp.stderr, 500)}

    ok = proc.returncode == 0 and profile_err is None and not rcodesign_path.startswith("MISSING")
    payload: dict[str, Any] = {
        "ok": ok,
        "command": "xcross doctor",
        "xcross_root": str(XCROSS_ROOT),
        "active_profile": profile_info if profile_info else None,
        "profile_error": profile_err,
        "available_profiles": profiles_available,
        "rcodesign": rcodesign_path,
        "flag_rules": str(rules_path) if rules_path.exists() else None,
        "driver_ok": proc.returncode == 0,
        "driver_output": proc.stdout.strip(),
        "duration_sec": round(time.time() - t0, 2),
    }
    if args.check_usb:
        payload["usb_devices"] = usb_devices
    if proc.stderr.strip():
        payload["stderr"] = _tail(proc.stderr)
    return _emit(payload, args.json)


# ---------------------------------------------------------------------------
# 2. build & lipo
# ---------------------------------------------------------------------------
def cmd_build(args: argparse.Namespace) -> int:
    t0 = time.time()
    script = XCROSS_ROOT / "tools" / "xcross-xcodebuild" / "xcross_xcodebuild.py"
    cmd = [sys.executable, str(script)]

    if args.project:
        cmd.extend(["-project", str(args.project)])
    if args.workspace:
        cmd.extend(["-workspace", str(args.workspace)])
    if args.scheme:
        cmd.extend(["-scheme", args.scheme])
    if args.target:
        cmd.extend(["-target", args.target])
    if args.configuration:
        cmd.extend(["-configuration", args.configuration])
    if args.sdk:
        cmd.extend(["-sdk", args.sdk])
    for arch in args.arch:
        cmd.extend(["-arch", arch])
    if args.profile:
        cmd.extend(["--profile", args.profile])
    if args.build_dir:
        cmd.extend(["--build-dir", str(args.build_dir)])
    if args.out_dir:
        cmd.extend(["--out-dir", str(args.out_dir)])
    if args.ipa_out:
        cmd.extend(["--ipa-out", str(args.ipa_out)])
    if args.dmg_out:
        cmd.extend(["--dmg-out", str(args.dmg_out)])
    if args.dmg:
        cmd.append("--dmg")
    if args.bundle_id:
        cmd.extend(["--bundle-id", args.bundle_id])
    for res in args.resource:
        cmd.extend(["--resource", str(res)])
    if args.p12_file:
        cmd.extend(["--p12-file", str(args.p12_file)])
    if args.p12_password_file:
        cmd.extend(["--p12-password-file", str(args.p12_password_file)])
    if args.mobileprovision:
        cmd.extend(["--mobileprovision", str(args.mobileprovision)])
    if args.no_sign:
        cmd.append("--no-sign")
    elif args.adhoc and not args.p12_file:
        cmd.append("--adhoc")
    if args.hardened_runtime:
        cmd.append("--hardened-runtime")
    if args.notarize:
        cmd.append("--notarize")
    if args.api_key_path:
        cmd.extend(["--api-key-path", str(args.api_key_path)])
    if args.jobs:
        cmd.extend(["--jobs", str(args.jobs)])
    if args.no_pack:
        cmd.append("--no-pack")
    if args.plan_only:
        cmd.append("--plan-only")
    if args.plan_out:
        cmd.extend(["--plan-out", str(args.plan_out)])
    if args.ue_root:
        cmd.extend(["--ue-root", str(args.ue_root)])
    if args.skip_compile:
        cmd.append("--skip-compile")
    if args.verbose:
        cmd.append("-v")
    for ov in args.override:
        cmd.append(ov)

    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode

    # Parse trailing JSON block emitted by xcross_xcodebuild.py
    parsed_targets: Any = None
    parsed_plan: Any = None
    stdout_text = proc.stdout or ""
    if proc.returncode == 0:
        if args.plan_only:
            if args.plan_out and Path(args.plan_out).exists():
                parsed_plan = json.loads(Path(args.plan_out).read_text(encoding="utf-8"))
            else:
                idx = stdout_text.find("{")
                if idx >= 0:
                    try:
                        parsed_plan = json.loads(stdout_text[idx:])
                    except Exception:
                        pass
        else:
            marker = stdout_text.rfind("\n{")
            if marker >= 0:
                try:
                    parsed_targets = json.loads(stdout_text[marker + 1 :])
                except Exception:
                    pass

    payload: dict[str, Any] = {
        "ok": proc.returncode == 0,
        "command": "xcross build",
        "returncode": proc.returncode,
        "duration_sec": round(time.time() - t0, 2),
        "targets": parsed_targets,
    }
    if parsed_plan is not None:
        payload["plan"] = parsed_plan
    if proc.returncode != 0:
        payload["stdout"] = _tail(stdout_text)
        payload["stderr"] = _tail(proc.stderr)
    return _emit(payload, True)


def cmd_lipo(args: argparse.Namespace) -> int:
    t0 = time.time()
    lipo_exe = XCROSS_ROOT / "bin" / "xcross-lipo.exe"
    cmd = [str(lipo_exe)] + args.lipo_args
    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode
    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": "xcross lipo",
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "duration_sec": round(time.time() - t0, 2),
        },
        True,
    )


# ---------------------------------------------------------------------------
# 3. pack (app / dmg / icns / ipa)
# ---------------------------------------------------------------------------
def cmd_pack_app(args: argparse.Namespace) -> int:
    t0 = time.time()
    script = XCROSS_ROOT / "tools" / "xcross-pack" / "xcross_pack.py"
    cmd = [
        sys.executable,
        str(script),
        "--binary", str(args.binary),
        "--app-name", args.app_name,
        "--bundle-id", args.bundle_id,
        "--out-dir", str(args.out_dir),
        "--version", args.version,
        "--build-number", args.build_number,
        "--platform", args.platform,
    ]
    if args.ipa_out:
        cmd.extend(["--ipa-out", str(args.ipa_out)])
    if args.dmg_out:
        cmd.extend(["--dmg-out", str(args.dmg_out)])
    if args.dmg:
        cmd.append("--dmg")
    if args.dmg_volname:
        cmd.extend(["--dmg-volname", args.dmg_volname])
    if args.no_applications_link:
        cmd.append("--no-applications-link")
    if args.min_ios:
        cmd.extend(["--min-ios", args.min_ios])
    if args.min_macos:
        cmd.extend(["--min-macos", args.min_macos])
    if args.profile:
        cmd.extend(["--profile", args.profile])
    if args.base_plist:
        cmd.extend(["--base-plist", str(args.base_plist)])
    if args.icon:
        cmd.extend(["--icon", str(args.icon)])
    if args.no_default_icon:
        cmd.append("--no-default-icon")
    if args.template_dir:
        cmd.extend(["--template-dir", str(args.template_dir)])
    for r in args.resource:
        cmd.extend(["--resource", str(r)])
    for x in args.xcframework:
        cmd.extend(["--xcframework", str(x)])
    for f in args.framework:
        cmd.extend(["--framework", str(f)])
    if args.mobileprovision:
        cmd.extend(["--mobileprovision", str(args.mobileprovision)])
    if args.entitlements:
        cmd.extend(["--entitlements", str(args.entitlements)])
    if args.p12_file:
        cmd.extend(["--p12-file", str(args.p12_file)])
    if args.p12_password_file:
        cmd.extend(["--p12-password-file", str(args.p12_password_file)])
    if args.p12_password is not None:
        cmd.extend(["--p12-password", args.p12_password])
    for w in args.wwdr_cert:
        cmd.extend(["--wwdr-cert", str(w)])
    if args.no_sign:
        cmd.append("--no-sign")
    elif args.adhoc or not args.p12_file:
        cmd.append("--adhoc")
    if args.hardened_runtime:
        cmd.append("--hardened-runtime")
    if args.for_notarization:
        cmd.append("--for-notarization")
    if args.timestamp_url:
        cmd.extend(["--timestamp-url", args.timestamp_url])
    if args.notarize:
        cmd.append("--notarize")
    if args.api_key_path:
        cmd.extend(["--api-key-path", str(args.api_key_path)])

    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode

    plat = detect_macho_platform(args.binary) if args.platform == "auto" else args.platform
    is_macos = plat in ("macos", "macosx")
    artifacts: dict[str, str] = {}
    if proc.returncode == 0:
        out_dir = Path(args.out_dir).resolve()
        if is_macos:
            artifacts["app"] = str(out_dir / f"{args.app_name}.app")
            if args.dmg_out:
                artifacts["dmg"] = str(Path(args.dmg_out).resolve())
            elif args.dmg:
                artifacts["dmg"] = str(out_dir / f"{args.app_name}.dmg")
        else:
            artifacts["app"] = str(out_dir / "Payload" / f"{args.app_name}.app")
            artifacts["ipa"] = str(Path(args.ipa_out).resolve() if args.ipa_out else (out_dir / f"{args.app_name}.ipa"))

    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": "xcross pack app",
            "returncode": proc.returncode,
            "platform": plat,
            "artifacts": artifacts,
            "stdout": _tail(proc.stdout),
            "stderr": _tail(proc.stderr),
            "duration_sec": round(time.time() - t0, 2),
        },
        True,
    )


def cmd_pack_dmg(args: argparse.Namespace) -> int:
    t0 = time.time()
    src = Path(args.src_dir).resolve()
    out = Path(args.out).resolve()
    volname = args.volname or (src.stem if src.name.endswith(".app") else src.name)
    tmp_stage: Path | None = None
    try:
        with _capture_stdout_if(args.json) as log_buf:
            # Allow passing either a staging directory OR a direct .app bundle
            stage_dir = src
            if src.is_dir() and src.name.endswith(".app"):
                tmp_stage = Path(tempfile.mkdtemp(prefix="xcross_dmg_stage_"))
                shutil.copytree(src, tmp_stage / src.name, symlinks=True)
                stage_dir = tmp_stage
            out.parent.mkdir(parents=True, exist_ok=True)
            create_udzo_dmg_from_dir(
                src_dir=stage_dir,
                dmg_out=out,
                vol_name=volname,
                applications_link=not args.no_applications_link,
                compression_level=args.compression,
            )
            signed = False
            if args.sign or args.p12_file or args.adhoc:
                rcodesign = find_rcodesign(None)
                run_rcodesign(
                    rcodesign,
                    out,
                    p12_file=args.p12_file,
                    p12_password_file=args.p12_password_file,
                    p12_password=args.p12_password,
                    extra_certs=args.wwdr_cert,
                    entitlements_xml=None,
                    adhoc=args.adhoc or (args.p12_file is None),
                    for_notarization=args.for_notarization,
                    timestamp_url=args.timestamp_url,
                )
                signed = True
        return _emit(
            {
                "ok": True,
                "command": "xcross pack dmg",
                "dmg": str(out),
                "size_bytes": out.stat().st_size,
                "volname": volname,
                "signed": signed,
                "log": _tail(log_buf.getvalue(), 1500) if args.json else "",
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross pack dmg",
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    finally:
        if tmp_stage and tmp_stage.exists():
            shutil.rmtree(tmp_stage, ignore_errors=True)


def cmd_pack_icns(args: argparse.Namespace) -> int:
    t0 = time.time()
    out = Path(args.out).resolve()
    try:
        with _capture_stdout_if(args.json):
            out.parent.mkdir(parents=True, exist_ok=True)
            generate_icns(out, source_png=args.png, label=args.label)
        return _emit(
            {
                "ok": True,
                "command": "xcross pack icns",
                "icns": str(out),
                "size_bytes": out.stat().st_size,
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross pack icns",
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )


def cmd_pack_ipa(args: argparse.Namespace) -> int:
    t0 = time.time()
    app_path = Path(args.app).resolve()
    out_ipa = Path(args.out).resolve()
    tmp_stage: Path | None = None
    try:
        if not app_path.is_dir() or not app_path.name.endswith(".app"):
            raise ValueError(f"--app must be an existing .app directory: {app_path}")
        info_plist = app_path / "Info.plist"
        exe_name = app_path.stem
        if info_plist.exists():
            info = plistlib.loads(info_plist.read_bytes())
            exe_name = str(info.get("CFBundleExecutable") or exe_name)

        if app_path.parent.name == "Payload":
            payload_root = app_path.parent
        else:
            tmp_stage = Path(tempfile.mkdtemp(prefix="xcross_ipa_stage_"))
            payload_root = tmp_stage / "Payload"
            payload_root.mkdir(parents=True, exist_ok=True)
            shutil.copytree(app_path, payload_root / app_path.name, symlinks=True)

        with _capture_stdout_if(args.json):
            create_ipa_streaming(payload_root, out_ipa, main_executable_name=exe_name)
        return _emit(
            {
                "ok": True,
                "command": "xcross pack ipa",
                "ipa": str(out_ipa),
                "executable": exe_name,
                "size_bytes": out_ipa.stat().st_size,
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross pack ipa",
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    finally:
        if tmp_stage and tmp_stage.exists():
            shutil.rmtree(tmp_stage, ignore_errors=True)


# ---------------------------------------------------------------------------
# 4. sign (bundle / resign-ipa / verify / notarize / inspect)
# ---------------------------------------------------------------------------
def _detect_app_is_macos(app_dir: Path) -> bool:
    return (app_dir / "Contents" / "Info.plist").exists() or (app_dir / "Contents" / "MacOS").exists()


def _read_app_bundle_id(app_dir: Path) -> str:
    is_macos = _detect_app_is_macos(app_dir)
    plist_path = (app_dir / "Contents" / "Info.plist") if is_macos else (app_dir / "Info.plist")
    if plist_path.exists():
        data = plistlib.loads(plist_path.read_bytes())
        return str(data.get("CFBundleIdentifier") or "")
    return ""


def cmd_sign_bundle(args: argparse.Namespace) -> int:
    t0 = time.time()
    target = Path(args.target).resolve()
    tmp_ent_dir: Path | None = None
    try:
        if not target.exists():
            raise FileNotFoundError(f"Target not found: {target}")
        rcodesign = find_rcodesign(None)
        adhoc = bool(args.adhoc or (args.p12_file is None))

        entitlements_xml = Path(args.entitlements).resolve() if args.entitlements else None
        with _capture_stdout_if(args.json) as log_buf:
            if target.is_dir() and target.name.endswith(".app"):
                is_macos = _detect_app_is_macos(target)
                bundle_id = args.bundle_id or _read_app_bundle_id(target)
                if args.mobileprovision:
                    mp = Path(args.mobileprovision).resolve()
                    embed_dst = (target / "Contents" / "embedded.provisionprofile") if is_macos else (target / "embedded.mobileprovision")
                    shutil.copy2(mp, embed_dst)
                    tmp_ent_dir = Path(tempfile.mkdtemp(prefix="xcross_ent_"))
                    entitlements_xml = build_entitlements_from_profile(
                        mp,
                        bundle_id or target.stem,
                        tmp_ent_dir / "derived.entitlements",
                        override_entitlements=entitlements_xml,
                    )
                sign_app_bundle_nested(
                    rcodesign=rcodesign,
                    app_dir=target,
                    is_macos=is_macos,
                    p12_file=args.p12_file,
                    p12_password_file=args.p12_password_file,
                    p12_password=args.p12_password,
                    extra_certs=args.wwdr_cert,
                    entitlements_xml=entitlements_xml,
                    adhoc=adhoc,
                    hardened_runtime=args.hardened_runtime,
                    for_notarization=args.for_notarization,
                    timestamp_url=args.timestamp_url,
                )
                mode = "macos_nested_app" if is_macos else "ios_nested_app"
            else:
                run_rcodesign(
                    rcodesign=rcodesign,
                    target=target,
                    p12_file=args.p12_file,
                    p12_password_file=args.p12_password_file,
                    p12_password=args.p12_password,
                    extra_certs=args.wwdr_cert,
                    entitlements_xml=entitlements_xml,
                    adhoc=adhoc,
                    binary_identifier=args.bundle_id,
                    hardened_runtime=args.hardened_runtime,
                    for_notarization=args.for_notarization,
                    timestamp_url=args.timestamp_url,
                )
                mode = "single_artifact"

        return _emit(
            {
                "ok": True,
                "command": "xcross sign bundle",
                "target": str(target),
                "mode": mode,
                "adhoc": adhoc,
                "hardened_runtime": bool(args.hardened_runtime),
                "entitlements_applied": bool(entitlements_xml and entitlements_xml.exists()),
                "log": _tail(log_buf.getvalue(), 1500) if args.json else "",
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross sign bundle",
                "target": str(target),
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    finally:
        if tmp_ent_dir and tmp_ent_dir.exists():
            shutil.rmtree(tmp_ent_dir, ignore_errors=True)


def cmd_sign_resign_ipa(args: argparse.Namespace) -> int:
    from xcross_device.debug_package import read_ipa_main

    t0 = time.time()
    ipa_in = Path(args.ipa).resolve()
    ipa_out = Path(args.out).resolve() if args.out else ipa_in.with_name(f"{ipa_in.stem}_resigned.ipa")
    tmp_dir = Path(tempfile.mkdtemp(prefix="xcross_resign_"))
    try:
        if not ipa_in.exists():
            raise FileNotFoundError(f"IPA not found: {ipa_in}")
        if ipa_in == ipa_out or (ipa_out.exists() and ipa_in.samefile(ipa_out)):
            raise ValueError("Choose a separate output path for the re-signed IPA.")
        with zipfile.ZipFile(ipa_in, "r") as zf:
            prefix, info, exe_name, _ = read_ipa_main(zf)
            zf.extractall(tmp_dir)

        payload_dir = tmp_dir / "Payload"
        app_dir = tmp_dir / prefix
        info_plist = app_dir / "Info.plist"
        bundle_id = args.bundle_id or info["CFBundleIdentifier"]

        if args.bundle_id:
            info["CFBundleIdentifier"] = args.bundle_id
            with open(info_plist, "wb") as f:
                plistlib.dump(info, f, fmt=plistlib.FMT_BINARY, sort_keys=True)

        entitlements_xml = Path(args.entitlements).resolve() if args.entitlements else None
        if args.mobileprovision:
            mp = Path(args.mobileprovision).resolve()
            shutil.copy2(mp, app_dir / "embedded.mobileprovision")
            entitlements_xml = build_entitlements_from_profile(
                mp,
                bundle_id or app_dir.stem,
                tmp_dir / "derived.entitlements",
                override_entitlements=entitlements_xml,
            )

        rcodesign = find_rcodesign(None)
        adhoc = bool(args.adhoc or (args.p12_file is None))
        with _capture_stdout_if(args.json) as log_buf:
            sign_app_bundle_nested(
                rcodesign=rcodesign,
                app_dir=app_dir,
                is_macos=False,
                p12_file=args.p12_file,
                p12_password_file=args.p12_password_file,
                p12_password=args.p12_password,
                extra_certs=args.wwdr_cert,
                entitlements_xml=entitlements_xml,
                adhoc=adhoc,
                timestamp_url=args.timestamp_url,
            )
            create_ipa_streaming(payload_dir, ipa_out, main_executable_name=exe_name)

        return _emit(
            {
                "ok": True,
                "command": "xcross sign resign-ipa",
                "input_ipa": str(ipa_in),
                "output_ipa": str(ipa_out),
                "bundle_id": bundle_id,
                "adhoc": adhoc,
                "size_bytes": ipa_out.stat().st_size,
                "log": _tail(log_buf.getvalue(), 1500) if args.json else "",
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross sign resign-ipa",
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_sign_verify(args: argparse.Namespace) -> int:
    t0 = time.time()
    target = Path(args.target).resolve()
    if not target.exists():
        return _emit({"ok": False, "command": "xcross sign verify", "error": f"Not found: {target}"}, args.json)

    checks: dict[str, Any] = {}
    overall_ok = True

    # 1) Local Windows static check
    if target.suffix.lower() == ".ipa" or (target.is_dir() and target.name.endswith(".app") and not _detect_app_is_macos(target)):
        # Use the same Mach-O and entitlement inspection as debug install, even
        # when the optional Rust device bridge is on disk.
        vcmd = [*_deploy_cmd(), "--json", "verify-ipa", str(target)]
        if args.target_udid:
            vcmd.extend(["--target-udid", args.target_udid])
        vp = _run_proc(vcmd, capture=True, timeout=60)
        parsed_v: Any = None
        try:
            parsed_v = json.loads(vp.stdout) if vp.stdout.strip() else {"rc": vp.returncode}
        except Exception:
            parsed_v = {"rc": vp.returncode, "stdout": _tail(vp.stdout), "stderr": _tail(vp.stderr)}
        checks["static_verify_ipa"] = parsed_v
        if vp.returncode != 0 or not isinstance(parsed_v, dict) or not parsed_v.get("ok"):
            vdata = parsed_v.get("data") if isinstance(parsed_v, dict) else None
            if not isinstance(vdata, dict):
                vdata = {}
            plats = [str(x).lower() for x in (vdata.get("supported_platforms") or [])]
            images = vdata.get("macho") or []
            has_sig = bool(vdata.get("has_code_signature") and images) and all(
                image.get("has_code_signature") for image in images
            )
            # Static signature presence does not establish device authorization.
            is_sim_bundle = ("iphonesimulator" in plats) and ("iphoneos" not in plats)
            if has_sig and (args.allow_adhoc or is_sim_bundle):
                checks["static_verify_ipa"]["accepted_static_only"] = True
                checks["static_verify_ipa"]["installable_on_physical_device"] = False
            else:
                overall_ok = False
    else:
        rcodesign = find_rcodesign(None)
        rp = _run_proc([str(rcodesign), "print-signature-info", str(target)], capture=True, timeout=60)
        checks["rcodesign_info"] = {
            "rc": rp.returncode,
            "stdout": _tail(rp.stdout, 2000),
            "stderr": _tail(rp.stderr, 1000),
        }
        if rp.returncode != 0:
            overall_ok = False

    # 2) Optional remote authoritative macOS `codesign --verify --deep --strict` (+ hdiutil verify)
    if args.mac_host:
        stamp = f"verify_{int(time.time())}"
        remote_dir = f"{DEFAULT_MAC_TMP_BASE}/{stamp}"
        _ssh_run(args.mac_host, f"mkdir -p {remote_dir}")
        up = _scp_upload(target, args.mac_host, f"{remote_dir}/{target.name}")
        if up.returncode != 0:
            checks["mac_verify"] = {"ok": False, "error": f"scp failed: {_tail(up.stderr, 800)}"}
            overall_ok = False
        else:
            qname = shlex.quote(target.name)
            if target.suffix.lower() == ".dmg":
                remote_script = f"""set -euo pipefail
cd {remote_dir}
hdiutil verify {qname}
codesign --verify --verbose=2 {qname}
MNT=/tmp/xcross_vfy_{stamp}
mkdir -p "$MNT"
hdiutil attach -nobrowse -readonly -mountpoint "$MNT" {qname}
trap 'hdiutil detach "$MNT" -force >/dev/null 2>&1 || true; rm -rf "$MNT" {remote_dir}' EXIT
for APP in "$MNT"/*.app; do
  if [ -d "$APP" ]; then
    echo "=== Verifying $APP ==="
    codesign --verify --deep --strict --verbose=2 "$APP"
    codesign -dvv "$APP" 2>&1 || true
    plutil -lint "$APP/Contents/Info.plist"
  fi
done
"""
            elif target.suffix.lower() == ".ipa":
                remote_script = f"""set -euo pipefail
cd {remote_dir}
trap 'rm -rf {remote_dir}' EXIT
unzip -q {qname} -d unpacked
APP=$(find unpacked/Payload -maxdepth 1 -name '*.app' | head -n 1)
codesign --verify --deep --strict --verbose=2 "$APP"
codesign -dvv "$APP" 2>&1 || true
plutil -lint "$APP/Info.plist"
"""
            else:
                remote_script = f"""set -euo pipefail
cd {remote_dir}
trap 'rm -rf {remote_dir}' EXIT
codesign --verify --deep --strict --verbose=2 {qname}
codesign -dvv {qname} 2>&1 || true
"""
            mp = _ssh_run(args.mac_host, remote_script, timeout=180)
            checks["mac_verify"] = {
                "ok": mp.returncode == 0,
                "rc": mp.returncode,
                "stdout": _tail(mp.stdout, 2000),
                "stderr": _tail(mp.stderr, 1500),
            }
            if mp.returncode != 0:
                overall_ok = False

    return _emit(
        {
            "ok": overall_ok,
            "command": "xcross sign verify",
            "target": str(target),
            "checks": checks,
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


def cmd_sign_notarize(args: argparse.Namespace) -> int:
    t0 = time.time()
    artifact = Path(args.artifact).resolve()
    api_key = Path(args.api_key_path).resolve()
    try:
        rcodesign = find_rcodesign(None)
        with _capture_stdout_if(args.json) as log_buf:
            notarize_and_staple(rcodesign, artifact, api_key)
        return _emit(
            {
                "ok": True,
                "command": "xcross sign notarize",
                "artifact": str(artifact),
                "stapled": True,
                "log": _tail(log_buf.getvalue(), 1500) if args.json else "",
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross sign notarize",
                "artifact": str(artifact),
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )


def cmd_sign_inspect(args: argparse.Namespace) -> int:
    t0 = time.time()
    target = Path(args.target).resolve()
    if not target.exists():
        return _emit({"ok": False, "command": "xcross sign inspect", "error": f"Not found: {target}"}, args.json)

    info: dict[str, Any] = {"target": str(target)}
    try:
        suf = target.suffix.lower()
        if suf in (".mobileprovision", ".provisionprofile"):
            mp = parse_mobileprovision(target)
            info["type"] = "provisioning_profile"
            info["name"] = mp.get("Name")
            info["uuid"] = mp.get("UUID")
            info["team_name"] = mp.get("TeamName")
            info["team_id"] = mp.get("TeamIdentifier")
            info["app_id_prefix"] = mp.get("ApplicationIdentifierPrefix")
            info["creation_date"] = str(mp.get("CreationDate"))
            info["expiration_date"] = str(mp.get("ExpirationDate"))
            info["provisions_all_devices"] = bool(mp.get("ProvisionsAllDevices", False))
            devices = mp.get("ProvisionedDevices") or []
            info["provisioned_device_count"] = len(devices)
            info["provisioned_devices"] = devices[:50]
            info["entitlements"] = mp.get("Entitlements", {})
        elif is_macho_file(target):
            info["type"] = "macho"
            info["detected_platform"] = detect_macho_platform(target)
            lipo_exe = XCROSS_ROOT / "bin" / "xcross-lipo.exe"
            lp = _run_proc([str(lipo_exe), "-info", str(target)], capture=True, timeout=30)
            info["lipo_info"] = lp.stdout.strip()
            rcodesign = find_rcodesign(None)
            rp = _run_proc([str(rcodesign), "print-signature-info", str(target)], capture=True, timeout=30)
            info["signature_info"] = _tail(rp.stdout, 2000)
        else:
            info["type"] = "bundle_or_artifact"
            rcodesign = find_rcodesign(None)
            rp = _run_proc([str(rcodesign), "print-signature-info", str(target)], capture=True, timeout=30)
            info["signature_info"] = _tail(rp.stdout, 2500)
            if rp.returncode != 0 and rp.stderr.strip():
                info["signature_stderr"] = _tail(rp.stderr, 1000)
        return _emit(
            {
                "ok": True,
                "command": "xcross sign inspect",
                "info": info,
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )
    except Exception as exc:
        return _emit(
            {
                "ok": False,
                "command": "xcross sign inspect",
                "error": str(exc),
                "duration_sec": round(time.time() - t0, 2),
            },
            args.json,
        )


# ---------------------------------------------------------------------------
# 5. install (ios-device / ios-sim / mac / vnc-snap)
# ---------------------------------------------------------------------------
def cmd_install_ios_device(args: argparse.Namespace) -> int:
    t0 = time.time()
    cmd = _device_cmd()
    if args.udid:
        cmd.extend(["--udid", args.udid])
    if args.auto_setup:
        cmd.append("--auto-setup")
    if args.json:
        cmd.append("--json")

    action = args.action
    cmd.append(action)

    if action in ("install", "verify-ipa"):
        if not args.ipa:
            return _emit({"ok": False, "command": f"xcross install ios-device {action}", "error": "--ipa is required"}, args.json)
        if action == "install":
            if args.clean:
                if args.bundle_id is not None:
                    from xcross_device.errors import XCrossDeviceError
                    from xcross_device.session import checked_clean_target

                    try:
                        checked_clean_target(args.ipa, args.bundle_id)
                    except XCrossDeviceError as exc:
                        return _emit({"command": "xcross install ios-device install", **exc.to_dict()}, args.json)
                cmd.append("--clean")
            if args.no_verify:
                cmd.append("--no-verify")
        cmd.append(str(args.ipa))
    elif action == "redeploy":
        if args.ipa:
            cmd.extend(["--ipa", str(args.ipa)])
        if args.bundle_id:
            cmd.extend(["--bundle-id", args.bundle_id])
        if args.out_dir:
            cmd.extend(["--out-dir", str(args.out_dir)])
        if args.duration is not None:
            cmd.extend(["--duration", str(args.duration)])
        if args.clean:
            cmd.append("--clean")
        if args.no_verify:
            cmd.append("--no-verify")
    elif action in ("launch", "uninstall", "kill"):
        if not args.bundle_id:
            return _emit({"ok": False, "command": f"xcross install ios-device {action}", "error": "--bundle-id is required"}, args.json)
        cmd.append(args.bundle_id)
    elif action == "screenshot":
        if args.out_dir:
            out_dir_p = Path(args.out_dir)
            out_file = out_dir_p if out_dir_p.suffix.lower() == ".png" else (out_dir_p / "screenshot.png")
            cmd.extend(["--out", str(out_file)])

    if args.extra:
        cmd.extend(args.extra)

    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode

    parsed: Any = None
    try:
        parsed = json.loads(proc.stdout) if proc.stdout.strip() else None
    except Exception:
        parsed = {"raw_stdout": _tail(proc.stdout)}

    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": f"xcross install ios-device {action}",
            "returncode": proc.returncode,
            "device_result": parsed,
            "stderr": _tail(proc.stderr) if proc.returncode != 0 else "",
            "duration_sec": round(time.time() - t0, 2),
        },
        True,
    )


def cmd_install_ios_sim(args: argparse.Namespace) -> int:
    t0 = time.time()
    if args.udid and args.udid.upper() in PROTECTED_SIM_UDIDS:
        return _emit(
            {
                "ok": False,
                "command": "xcross install ios-sim",
                "error": f"Refused: UDID {args.udid} is protected and must never be used for testing.",
            },
            args.json,
        )

    sim_script = XCROSS_ROOT / "tools" / "xcross-deploy" / "xcross_parallel_sim.py"
    out_dir = Path(args.out_dir).resolve() if args.out_dir else (
        XCROSS_ROOT / ".ultragamestudio" / "tests" / f"sim_{args.lane or 'udid'}_{int(time.time())}"
    )
    cmd = [sys.executable, str(sim_script), "--out-dir", str(out_dir), "--host", args.host]
    if args.lane:
        cmd.extend(["--lane", args.lane])
    else:
        cmd.extend(["--udid", args.udid])
    if args.ipa:
        cmd.extend(["--ipa", str(args.ipa)])
    if args.remote_ipa:
        cmd.extend(["--remote-ipa", args.remote_ipa])
    if args.bundle_id:
        cmd.extend(["--bundle-id", args.bundle_id])
    if args.duration_sec is not None:
        cmd.extend(["--duration-sec", str(args.duration_sec)])
    if args.sample_interval is not None:
        cmd.extend(["--sample-interval", str(args.sample_interval)])
    if args.screenshot_interval is not None:
        cmd.extend(["--screenshot-interval", str(args.screenshot_interval)])
    if args.initial_wait_sec is not None:
        cmd.extend(["--initial-wait-sec", str(args.initial_wait_sec)])
    if args.clean_install:
        cmd.append("--clean-install")
    if args.no_gui:
        cmd.append("--no-gui")
    if args.leave_running:
        cmd.append("--leave-running")
    if args.fail_on_black:
        cmd.append("--fail-on-black")
    if args.attach:
        cmd.append("--attach")

    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode

    result_json = out_dir / "result.json"
    parsed_result: Any = None
    if result_json.exists():
        try:
            parsed_result = json.loads(result_json.read_text(encoding="utf-8"))
        except Exception:
            pass
    screenshots = [str(p) for p in sorted(out_dir.glob("*.png"))]
    ok = proc.returncode == 0
    black_check_info: Any = None
    if getattr(args, "agent_black_check", False) and args.udid:
        if args.udid.upper() in PROTECTED_SIM_UDIDS:
            black_check_info = {"ok": False, "error": "protected_udid"}
            ok = False
        else:
            try:
                sys.path.insert(0, str(_TOOLS_DIR / "xcross-ide"))
                from xcross_sim_cli import _is_black_png
                from sim_workbench import SimWorkbench

                wb = SimWorkbench(None)
                try:
                    st, raw = wb.screenshot_bytes(args.udid, "png")
                finally:
                    wb.stop()
                if st == 200 and raw[:4] == b"\x89PNG":
                    black, stats = _is_black_png(raw)
                    black_check_info = {"ok": not black, "status": st, "isBlack": black, **stats}
                    if black:
                        ok = False
                else:
                    black_check_info = {"ok": False, "status": st, "error": "agent screenshot failed"}
                    ok = False
            except Exception as exc:
                black_check_info = {"ok": False, "error": str(exc)}
                ok = False
    payload = {
        "ok": ok,
        "command": "xcross install ios-sim",
        "returncode": 0 if ok else (proc.returncode or 1),
        "out_dir": str(out_dir),
        "result": parsed_result,
        "screenshots": screenshots,
        "stdout": _tail(proc.stdout) if proc.returncode != 0 else "",
        "stderr": _tail(proc.stderr) if proc.returncode != 0 else "",
        "duration_sec": round(time.time() - t0, 2),
    }
    if black_check_info is not None:
        payload["agentBlackCheck"] = black_check_info
    return _emit(payload, True)


def cmd_install_mac(args: argparse.Namespace) -> int:
    t0 = time.time()
    artifact = Path(args.artifact).resolve()
    if not artifact.exists():
        return _emit({"ok": False, "command": "xcross install mac", "error": f"Artifact not found: {artifact}"}, args.json)

    stamp = f"mac_{int(time.time())}"
    remote_dir = f"{DEFAULT_MAC_TMP_BASE}/{stamp}"
    mk = _ssh_run(args.host, f"mkdir -p {remote_dir}")
    if mk.returncode != 0:
        return _emit({"ok": False, "command": "xcross install mac", "error": f"SSH mkdir failed: {_tail(mk.stderr)}"}, args.json)

    up = _scp_upload(artifact, args.host, f"{remote_dir}/{artifact.name}")
    if up.returncode != 0:
        return _emit({"ok": False, "command": "xcross install mac", "error": f"SCP upload failed: {_tail(up.stderr)}"}, args.json)

    qname = shlex.quote(artifact.name)
    is_dmg = artifact.suffix.lower() == ".dmg"
    install_dir = shlex.quote(args.install_dir) if args.install_to_apps else ""
    keep_mounted = "1" if args.keep_mounted else "0"
    open_finder = "1" if args.open_finder else "0"
    do_launch = "1" if args.launch else "0"
    launch_arch = args.launch_arch
    wait_sec = int(args.wait_sec)

    remote_script = f"""set -euo pipefail
cd {remote_dir}
APP_PATH=""
MNT_DIR=""

if [ "{1 if is_dmg else 0}" = "1" ]; then
  echo "=== [1] hdiutil verify ==="
  hdiutil verify {qname}
  echo "=== [2] codesign verify DMG ==="
  codesign --verify --verbose=2 {qname}
  MNT_DIR="/tmp/xcross_mnt_{stamp}"
  mkdir -p "$MNT_DIR"
  hdiutil attach -nobrowse -mountpoint "$MNT_DIR" {qname}
  if [ "{open_finder}" = "1" ]; then
    open "$MNT_DIR" || true
  fi
  APP_PATH=$(find "$MNT_DIR" -maxdepth 1 -name '*.app' | head -n 1)
else
  APP_PATH="{remote_dir}/{artifact.name}"
fi

if [ -z "$APP_PATH" ] || [ ! -d "$APP_PATH" ]; then
  echo "ERROR: No .app found to verify/install" >&2
  exit 2
fi

echo "=== [3] codesign & plist verify ($APP_PATH) ==="
codesign --verify --deep --strict --verbose=2 "$APP_PATH"
plutil -lint "$APP_PATH/Contents/Info.plist"
EXE_NAME=$(defaults read "$APP_PATH/Contents/Info" CFBundleExecutable)
EXE_PATH="$APP_PATH/Contents/MacOS/$EXE_NAME"
file "$EXE_PATH"

TARGET_APP="$APP_PATH"
if [ -n "{install_dir}" ]; then
  echo "=== [4] Installing into {install_dir} ==="
  mkdir -p {install_dir}
  DEST_APP="{install_dir}/$(basename "$APP_PATH")"
  rm -rf "$DEST_APP"
  ditto "$APP_PATH" "$DEST_APP"
  TARGET_APP="$DEST_APP"
  EXE_PATH="$TARGET_APP/Contents/MacOS/$EXE_NAME"
fi

if [ "{do_launch}" = "1" ]; then
  echo "=== [5] Launching ($TARGET_APP, arch={launch_arch}) ==="
  if [ "{launch_arch}" = "native" ]; then
    open -n "$TARGET_APP"
  elif [ "{launch_arch}" = "arm64" ]; then
    arch -arm64 "$EXE_PATH" >/tmp/xcross_app_arm64_{stamp}.log 2>&1 &
    echo "PID_ARM64=$!"
  elif [ "{launch_arch}" = "x86_64" ]; then
    arch -x86_64 "$EXE_PATH" >/tmp/xcross_app_x86_64_{stamp}.log 2>&1 &
    echo "PID_X86_64=$!"
  elif [ "{launch_arch}" = "both" ]; then
    arch -arm64 "$EXE_PATH" >/tmp/xcross_app_arm64_{stamp}.log 2>&1 &
    echo "PID_ARM64=$!"
    sleep 1
    arch -x86_64 "$EXE_PATH" >/tmp/xcross_app_x86_64_{stamp}.log 2>&1 &
    echo "PID_X86_64=$!"
  fi
  sleep {wait_sec}
  pgrep -fl "$EXE_NAME" || true
fi

if [ -n "$MNT_DIR" ] && [ "{keep_mounted}" = "0" ] && [ "{do_launch}" = "0" ]; then
  hdiutil detach "$MNT_DIR" -force >/dev/null 2>&1 || true
  rmdir "$MNT_DIR" 2>/dev/null || true
fi
echo "DONE_TARGET_APP=$TARGET_APP"
"""
    rp = _ssh_run(args.host, remote_script, timeout=240)
    return _emit(
        {
            "ok": rp.returncode == 0,
            "command": "xcross install mac",
            "host": args.host,
            "artifact": str(artifact),
            "remote_dir": remote_dir,
            "stdout": _tail(rp.stdout, 3000),
            "stderr": _tail(rp.stderr, 1500),
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


def cmd_install_vnc_snap(args: argparse.Namespace) -> int:
    t0 = time.time()
    ps_script = XCROSS_ROOT / ".ultragamestudio" / "scripts" / "capture_tigervnc_window.ps1"
    if not ps_script.exists():
        return _emit({"ok": False, "command": "xcross install vnc-snap", "error": f"Missing {ps_script}"}, args.json)
    out_prefix = Path(args.out_prefix).resolve() if args.out_prefix else (
        XCROSS_ROOT / ".ultragamestudio" / "temp" / f"vnc_snap_{int(time.time())}"
    )
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script), "-OutPrefix", str(out_prefix)]
    if args.no_bring_to_front:
        cmd.append("-NoBringToFront")
    proc = _run_proc(cmd, capture=True, timeout=90)
    pw_img = Path(f"{out_prefix}_pw.png")
    scr_img = Path(f"{out_prefix}_screen.png")
    found = [str(p) for p in (pw_img, scr_img) if p.exists()]
    ok = proc.returncode == 0 and len(found) > 0 and "NO_VNC_WINDOW_FOUND" not in proc.stdout
    return _emit(
        {
            "ok": ok,
            "command": "xcross install vnc-snap",
            "images": found,
            "stdout": proc.stdout.strip(),
            "stderr": _tail(proc.stderr, 800),
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


# ---------------------------------------------------------------------------
# 6. xcode (list / pull / extract-xip / verify / canary / use / rules)
# ---------------------------------------------------------------------------
def cmd_xcode_list(args: argparse.Namespace) -> int:
    t0 = time.time()
    active_name, prof_jsons = list_profiles(XCROSS_ROOT)
    if not active_name:
        try:
            active_name = load_profile(None, xcross_root=XCROSS_ROOT).name
        except Exception:
            active_name = ""
    items = []
    for pj in prof_jsons:
        pname = pj.parent.name
        try:
            prof = load_profile(pname, xcross_root=XCROSS_ROOT)
            items.append(
                {
                    "name": prof.name,
                    "active": prof.name == active_name,
                    "xcode_version": prof.xcode_version,
                    "xcode_build": prof.xcode_build,
                    "dt_xcode": prof.dt_xcode,
                    "sdks": sorted(prof.sdks.keys()),
                    "path": str(prof.profile_dir),
                }
            )
        except Exception as exc:
            items.append({"name": pname, "active": False, "error": str(exc), "path": str(pj.parent)})

    return _emit(
        {
            "ok": True,
            "command": "xcross xcode list",
            "active_profile": active_name,
            "profiles": items,
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


def cmd_xcode_verify(args: argparse.Namespace) -> int:
    t0 = time.time()
    driver = XCROSS_ROOT / "bin" / "xcross-driver.exe"
    dcmd = [str(driver), "doctor"]
    if args.profile:
        dcmd.extend(["--profile", args.profile])
    dp = _run_proc(dcmd, capture=True, timeout=60)

    prof = load_profile(args.profile, xcross_root=XCROSS_ROOT)
    extract_script = XCROSS_ROOT / "tools" / "sdk-extractor" / "xcross_sdk_extract.py"
    sdk_checks: dict[str, Any] = {}
    all_sdks_ok = True
    for key, meta in prof.sdks.items():
        vp = _run_proc(
            [
                sys.executable,
                str(extract_script),
                "verify",
                "--sdk",
                str(meta.path),
                "--rt-dir",
                str(prof.darwin_rt_dir),
            ],
            capture=True,
            timeout=60,
        )
        sdk_checks[key] = {
            "ok": vp.returncode == 0,
            "path": str(meta.path),
            "version": meta.version,
            "stdout": vp.stdout.strip(),
            "stderr": vp.stderr.strip(),
        }
        if vp.returncode != 0:
            all_sdks_ok = False
    ok = dp.returncode == 0 and all_sdks_ok and len(sdk_checks) > 0
    return _emit(
        {
            "ok": ok,
            "command": "xcross xcode verify",
            "profile": prof.name,
            "driver_ok": dp.returncode == 0,
            "sdk_verify_ok": all_sdks_ok,
            "sdk_checks": sdk_checks,
            "driver_output": dp.stdout.strip(),
            "stderr": _tail(dp.stderr).strip(),
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


def cmd_xcode_pull(args: argparse.Namespace) -> int:
    t0 = time.time()
    script = XCROSS_ROOT / "tools" / "sdk-extractor" / "xcross_sdk_extract.py"
    cmd = [
        sys.executable,
        str(script),
        "pull-mac",
        "--host", args.host,
        "--xcode-path", args.xcode_path,
        "--platforms", args.platforms,
    ]
    if args.profile_name:
        cmd.extend(["--profile-name", args.profile_name])
    if args.dest:
        cmd.extend(["--dest", str(args.dest)])
    if args.activate:
        cmd.append("--activate")
    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode
    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": "xcross xcode pull",
            "returncode": proc.returncode,
            "stdout": _tail(proc.stdout),
            "stderr": _tail(proc.stderr),
            "duration_sec": round(time.time() - t0, 2),
        },
        True,
    )


def cmd_xcode_extract_xip(args: argparse.Namespace) -> int:
    t0 = time.time()
    script = XCROSS_ROOT / "tools" / "sdk-extractor" / "xcross_sdk_extract.py"
    dest = Path(args.dest).resolve() if args.dest else (XCROSS_ROOT / "profiles" / args.profile_name)
    cmd = [
        sys.executable,
        str(script),
        "extract-xip",
        "--xip", str(args.xip),
        "--dest", str(dest),
        "--platforms", args.platforms,
    ]
    if args.activate:
        cmd.append("--activate")
    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode
    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": "xcross xcode extract-xip",
            "dest": str(dest),
            "returncode": proc.returncode,
            "stdout": _tail(proc.stdout),
            "stderr": _tail(proc.stderr),
            "duration_sec": round(time.time() - t0, 2),
        },
        True,
    )


def cmd_xcode_use(args: argparse.Namespace) -> int:
    t0 = time.time()
    script = XCROSS_ROOT / "tools" / "sdk-extractor" / "xcross_sdk_extract.py"
    proc = _run_proc([sys.executable, str(script), "use-profile", "--name", args.name], capture=True, timeout=30)
    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": "xcross xcode use",
            "active_profile": args.name if proc.returncode == 0 else None,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


def cmd_xcode_canary(args: argparse.Namespace) -> int:
    t0 = time.time()
    script = XCROSS_ROOT / "scripts" / "canary-suite" / "run_canary.py"
    out_root = Path(args.out_root).resolve() if args.out_root else (
        XCROSS_ROOT / ".ultragamestudio" / "temp" / f"canary_{args.profile or 'active'}_{int(time.time())}"
    )
    cmd = [sys.executable, str(script), "--out-root", str(out_root), "--host", args.host]
    if args.profile:
        cmd.extend(["--profile", args.profile])
    if args.skip_mac:
        cmd.append("--skip-mac")
    proc = _run_proc(cmd, capture=args.json)
    if not args.json:
        return proc.returncode

    report_path = out_root / "canary_report.json"
    report: Any = None
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return _emit(
        {
            "ok": proc.returncode == 0,
            "command": "xcross xcode canary",
            "returncode": proc.returncode,
            "report_path": str(report_path) if report_path.exists() else None,
            "report": report,
            "stdout": _tail(proc.stdout) if proc.returncode != 0 else "",
            "stderr": _tail(proc.stderr) if proc.returncode != 0 else "",
            "duration_sec": round(time.time() - t0, 2),
        },
        True,
    )


def cmd_xcode_rules(args: argparse.Namespace) -> int:
    t0 = time.time()
    rules_path = XCROSS_ROOT / "rules" / "apple-flags.json"
    if not rules_path.exists():
        return _emit({"ok": False, "command": "xcross xcode rules", "error": f"Missing {rules_path}"}, args.json)
    data = json.loads(rules_path.read_text(encoding="utf-8"))

    changed = False
    if args.add_strip:
        lst = data.setdefault("strip_exact", [])
        if args.add_strip not in lst:
            lst.append(args.add_strip)
            changed = True
    if args.add_strip_with_arg:
        lst = data.setdefault("strip_with_arg", [])
        if args.add_strip_with_arg not in lst:
            lst.append(args.add_strip_with_arg)
            changed = True
    if args.add_strip_prefix:
        lst = data.setdefault("strip_prefixes", [])
        if args.add_strip_prefix not in lst:
            lst.append(args.add_strip_prefix)
            changed = True

    if changed:
        rules_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return _emit(
        {
            "ok": True,
            "command": "xcross xcode rules",
            "rules_path": str(rules_path),
            "changed": changed,
            "counts": {
                "strip_exact": len(data.get("strip_exact", [])),
                "strip_with_arg": len(data.get("strip_with_arg", [])),
                "strip_prefixes": len(data.get("strip_prefixes", [])),
                "rewrite_exact": len(data.get("rewrite_exact", {})),
            },
            "rules": data if args.show else None,
            "duration_sec": round(time.time() - t0, 2),
        },
        args.json,
    )


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------
def _add_json_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="Emit structured JSON output for AI parsing")


def _add_signing_flags(p: argparse.ArgumentParser, include_notary: bool = False) -> None:
    p.add_argument("--p12-file", type=Path, default=None, help="Apple signing certificate (.p12)")
    p.add_argument("--p12-password-file", type=Path, default=None, help="File containing .p12 password")
    p.add_argument("--p12-password", default=None, help="Inline .p12 password (prefer --p12-password-file)")
    p.add_argument("--wwdr-cert", action="append", default=[], type=Path, help="Apple WWDR intermediate cert")
    p.add_argument("--mobileprovision", type=Path, default=None, help="Provisioning profile (.mobileprovision/.provisionprofile)")
    p.add_argument("--entitlements", type=Path, default=None, help="Entitlements XML plist")
    p.add_argument("--adhoc", action="store_true", help="Ad-hoc sign (default when --p12-file is omitted)")
    p.add_argument("--hardened-runtime", action="store_true", help="Enable macOS Hardened Runtime")
    p.add_argument("--for-notarization", action="store_true", help="Enable rcodesign --for-notarization checks")
    p.add_argument("--timestamp-url", default=None, help="RFC3161 timestamp server URL")
    if include_notary:
        p.add_argument("--notarize", action="store_true", help="Submit to Apple Notary API and staple ticket")
        p.add_argument("--api-key-path", type=Path, default=None, help="App Store Connect API key JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="xcross",
        description="XCodeCross Unified AI-First CLI (Build / Pack / Sign / Install / Update Xcode)",
    )
    sub = parser.add_subparsers(dest="domain", required=True)
    sub.add_parser("device", help="Python USB bridge and developer device tools")
    sub.add_parser("debug", help="Windows iOS build, packaging, signing handoff and native LLDB")
    sub.add_parser("instruments", help="Record iOS performance, inspect VM or collect Metal captures")

    # --- doctor ---
    p_doc = sub.add_parser("doctor", help="Check toolchain, active Xcode profile, SDKs, rcodesign, USB devices")
    p_doc.add_argument("--profile", default=None)
    p_doc.add_argument("--check-usb", action="store_true", help="Also query connected USB iOS devices")
    _add_json_flag(p_doc)
    p_doc.set_defaults(func=cmd_doctor)

    # --- build ---
    p_bld = sub.add_parser("build", help="Compile & optionally package any .xcodeproj / .xcworkspace")
    p_bld.add_argument("-p", "--project", type=Path, default=None)
    p_bld.add_argument("-w", "--workspace", type=Path, default=None)
    p_bld.add_argument("-s", "--scheme", default=None)
    p_bld.add_argument("-t", "--target", default=None)
    p_bld.add_argument("-c", "--configuration", default="Release")
    p_bld.add_argument("--sdk", choices=["iphoneos", "iphonesimulator", "macosx", "macos", "ios", "iossim"], default=None)
    p_bld.add_argument("--arch", action="append", default=[], help="Repeatable target arch (e.g. --arch arm64 --arch x86_64)")
    p_bld.add_argument("--profile", default=None)
    p_bld.add_argument("--build-dir", type=Path, default=None)
    p_bld.add_argument("--out-dir", type=Path, default=None)
    p_bld.add_argument("--ipa-out", type=Path, default=None)
    p_bld.add_argument("--dmg-out", type=Path, default=None)
    p_bld.add_argument("--dmg", action="store_true")
    p_bld.add_argument("--bundle-id", default=None)
    p_bld.add_argument("--resource", action="append", default=[], type=Path)
    p_bld.add_argument("--p12-file", type=Path, default=None)
    p_bld.add_argument("--p12-password-file", type=Path, default=None)
    p_bld.add_argument("--mobileprovision", type=Path, default=None)
    p_bld.add_argument("--adhoc", action="store_true")
    p_bld.add_argument("--no-sign", action="store_true")
    p_bld.add_argument("--hardened-runtime", action="store_true")
    p_bld.add_argument("--notarize", action="store_true")
    p_bld.add_argument("--api-key-path", type=Path, default=None)
    p_bld.add_argument("--jobs", type=int, default=8)
    p_bld.add_argument("--no-pack", action="store_true")
    p_bld.add_argument("--plan-only", action="store_true")
    p_bld.add_argument("--plan-out", type=Path, default=None)
    p_bld.add_argument("--ue-root", type=Path, default=None)
    p_bld.add_argument("--skip-compile", action="store_true")
    p_bld.add_argument("--override", action="append", default=[], help="Xcode build setting override KEY=VALUE (repeatable)")
    p_bld.add_argument("-v", "--verbose", action="store_true")
    _add_json_flag(p_bld)
    p_bld.set_defaults(func=cmd_build)

    # --- lipo ---
    p_lipo = sub.add_parser("lipo", help="Wrap native xcross-lipo (-create / -info / -archs / -thin)")
    _add_json_flag(p_lipo)
    p_lipo.add_argument("lipo_args", nargs=argparse.REMAINDER)
    p_lipo.set_defaults(func=cmd_lipo)

    # --- pack ---
    p_pack = sub.add_parser("pack", help="Package .app / .ipa / .dmg / .icns")
    pack_sub = p_pack.add_subparsers(dest="pack_cmd", required=True)

    p_pa = pack_sub.add_parser("app", help="Package compiled Mach-O into iOS .app/.ipa or macOS .app/.dmg")
    p_pa.add_argument("--binary", required=True, type=Path)
    p_pa.add_argument("--app-name", required=True)
    p_pa.add_argument("--bundle-id", required=True)
    p_pa.add_argument("--out-dir", required=True, type=Path)
    p_pa.add_argument("--ipa-out", type=Path, default=None)
    p_pa.add_argument("--dmg-out", type=Path, default=None)
    p_pa.add_argument("--dmg", action="store_true")
    p_pa.add_argument("--dmg-volname", default=None)
    p_pa.add_argument("--no-applications-link", action="store_true")
    p_pa.add_argument("--version", default="1.0.0")
    p_pa.add_argument("--build-number", default="1")
    p_pa.add_argument("--min-ios", default=None)
    p_pa.add_argument("--min-macos", default=None)
    p_pa.add_argument("--platform", choices=["auto", "iphoneos", "iphonesimulator", "macosx", "macos"], default="auto")
    p_pa.add_argument("--profile", default=None)
    p_pa.add_argument("--base-plist", type=Path, default=None)
    p_pa.add_argument("--icon", type=Path, default=None)
    p_pa.add_argument("--no-default-icon", action="store_true")
    p_pa.add_argument("--template-dir", type=Path, default=None)
    p_pa.add_argument("--resource", action="append", default=[], type=Path)
    p_pa.add_argument("--xcframework", action="append", default=[], type=Path)
    p_pa.add_argument("--framework", action="append", default=[], type=Path)
    p_pa.add_argument("--no-sign", action="store_true")
    _add_signing_flags(p_pa, include_notary=True)
    _add_json_flag(p_pa)
    p_pa.set_defaults(func=cmd_pack_app)

    p_pd = pack_sub.add_parser("dmg", help="Build native Windows UDZO .dmg from a staging dir or .app")
    p_pd.add_argument("--src-dir", required=True, type=Path, help="Staging dir or direct .app bundle")
    p_pd.add_argument("--out", required=True, type=Path, help="Output .dmg path")
    p_pd.add_argument("--volname", default=None)
    p_pd.add_argument("--no-applications-link", action="store_true")
    p_pd.add_argument("--compression", type=int, choices=range(10), default=6)
    p_pd.add_argument("--sign", action="store_true", help="Also sign the generated .dmg")
    _add_signing_flags(p_pd, include_notary=False)
    _add_json_flag(p_pd)
    p_pd.set_defaults(func=cmd_pack_dmg)

    p_pi = pack_sub.add_parser("icns", help="Generate macOS .icns icon natively on Windows")
    p_pi.add_argument("--out", required=True, type=Path)
    p_pi.add_argument("--png", type=Path, default=None)
    p_pi.add_argument("--label", default="XC")
    _add_json_flag(p_pi)
    p_pi.set_defaults(func=cmd_pack_icns)

    p_pipa = pack_sub.add_parser("ipa", help="Stream-package an existing iOS .app into a POSIX-compliant .ipa")
    p_pipa.add_argument("--app", required=True, type=Path)
    p_pipa.add_argument("--out", required=True, type=Path)
    _add_json_flag(p_pipa)
    p_pipa.set_defaults(func=cmd_pack_ipa)

    # --- sign ---
    p_sign = sub.add_parser("sign", help="Standalone sign, IPA resign, verify, inspect, Apple Notary")
    sign_sub = p_sign.add_subparsers(dest="sign_cmd", required=True)

    p_sb = sign_sub.add_parser("bundle", help="Sign .app (nested inside-out), .dmg, .framework, .dylib, or Mach-O")
    p_sb.add_argument("--target", required=True, type=Path)
    p_sb.add_argument("--bundle-id", default=None)
    _add_signing_flags(p_sb, include_notary=False)
    _add_json_flag(p_sb)
    p_sb.set_defaults(func=cmd_sign_bundle)

    p_sr = sign_sub.add_parser("resign-ipa", help="Unpack, replace profile/entitlements, inside-out re-sign, and repack .ipa")
    p_sr.add_argument("--ipa", required=True, type=Path)
    p_sr.add_argument("--out", type=Path, default=None)
    p_sr.add_argument("--bundle-id", default=None)
    _add_signing_flags(p_sr, include_notary=False)
    _add_json_flag(p_sr)
    p_sr.set_defaults(func=cmd_sign_resign_ipa)

    p_sv = sign_sub.add_parser("verify", help="Verify signature locally (static) and optionally on remote Mac")
    p_sv.add_argument("--target", required=True, type=Path)
    p_sv.add_argument("--target-udid", default=None, help="Expected iOS device UDID in mobileprovision")
    p_sv.add_argument("--mac-host", default=None, help="Optional Mac SSH host for authoritative codesign/hdiutil verify")
    p_sv.add_argument("--allow-adhoc", action="store_true", help="Accept valid Ad-hoc/Simulator signatures without physical-device provisioning")
    _add_json_flag(p_sv)
    p_sv.set_defaults(func=cmd_sign_verify)

    p_sn = sign_sub.add_parser("notarize", help="Submit macOS .dmg/.app/.zip to Apple Notary API and staple ticket")
    p_sn.add_argument("--artifact", required=True, type=Path)
    p_sn.add_argument("--api-key-path", required=True, type=Path)
    _add_json_flag(p_sn)
    p_sn.set_defaults(func=cmd_sign_notarize)

    p_si = sign_sub.add_parser("inspect", help="Inspect Mach-O, signature metadata, or .mobileprovision profile")
    p_si.add_argument("--target", required=True, type=Path)
    _add_json_flag(p_si)
    p_si.set_defaults(func=cmd_sign_inspect)

    # --- install ---
    p_inst = sub.add_parser("install", help="Deploy & test on USB iOS device, Mac Simulator, Mac .dmg/.app, TigerVNC")
    inst_sub = p_inst.add_subparsers(dest="inst_cmd", required=True)

    p_id = inst_sub.add_parser("ios-device", help="USB iOS device bridge (Rust or Python)")
    p_id.add_argument(
        "--action",
        required=True,
        choices=["devices", "doctor", "prepare", "install", "redeploy", "launch", "uninstall", "kill", "screenshot", "syslog", "crash", "verify-ipa"],
    )
    p_id.add_argument("--ipa", type=Path, default=None)
    p_id.add_argument("--bundle-id", default=None)
    p_id.add_argument("--udid", default=None)
    p_id.add_argument("--out-dir", type=Path, default=None)
    p_id.add_argument("--duration", type=int, default=None)
    p_id.add_argument("--clean", action="store_true", help="Uninstall the target and delete its sandbox before installation")
    p_id.add_argument("--no-verify", action="store_true")
    p_id.add_argument("--auto-setup", action="store_true")
    p_id.add_argument("--extra", nargs="*", default=[])
    _add_json_flag(p_id)
    p_id.set_defaults(func=cmd_install_ios_device)

    p_is = inst_sub.add_parser("ios-sim", help="Remote Mac parallel-safe iOS Simulator smoke/soak run")
    grp = p_is.add_mutually_exclusive_group(required=True)
    grp.add_argument("--lane", choices=["lane0", "lane1", "lane2", "lane3"])
    grp.add_argument("--udid")
    p_is.add_argument("--ipa", type=Path, default=None)
    p_is.add_argument("--remote-ipa", default=None)
    p_is.add_argument("--bundle-id", default=None)
    p_is.add_argument("--host", default="macmini")
    p_is.add_argument("--out-dir", type=Path, default=None)
    p_is.add_argument("--duration-sec", type=int, default=20)
    p_is.add_argument("--sample-interval", type=int, default=5)
    p_is.add_argument("--screenshot-interval", type=int, default=5)
    p_is.add_argument("--initial-wait-sec", type=int, default=3)
    p_is.add_argument("--clean-install", action="store_true")
    p_is.add_argument("--no-gui", action="store_true")
    p_is.add_argument("--leave-running", action="store_true")
    p_is.add_argument("--fail-on-black", action="store_true")
    p_is.add_argument("--attach", action="store_true")
    p_is.add_argument("--agent-black-check", action="store_true", help="Optionally run an XCrossSimAgent screenshot black-frame check after smoke")
    _add_json_flag(p_is)
    p_is.set_defaults(func=cmd_install_ios_sim)

    p_im = inst_sub.add_parser("mac", help="Upload, verify, mount, install, and optionally launch macOS .dmg/.app on Mac")
    p_im.add_argument("--artifact", required=True, type=Path, help="Local .dmg or .app path")
    p_im.add_argument("--host", default="macmini")
    p_im.add_argument("--install-to-apps", action="store_true", help="Copy .app into --install-dir")
    p_im.add_argument("--install-dir", default="/Applications", help="Destination folder when --install-to-apps is set")
    p_im.add_argument("--launch", action="store_true", help="Launch the app on Mac")
    p_im.add_argument("--launch-arch", choices=["native", "arm64", "x86_64", "both"], default="native")
    p_im.add_argument("--wait-sec", type=int, default=3, help="Seconds to wait after launch before pgrep check")
    p_im.add_argument("--keep-mounted", action="store_true", help="Keep DMG mounted after verification")
    p_im.add_argument("--open-finder", action="store_true", help="Open mounted DMG window in Finder")
    _add_json_flag(p_im)
    p_im.set_defaults(func=cmd_install_mac)

    p_iv = inst_sub.add_parser("vnc-snap", help="Capture local TigerVNC Mac desktop screenshot (lock-safe)")
    p_iv.add_argument("--out-prefix", type=Path, default=None)
    p_iv.add_argument("--no-bring-to-front", action="store_true")
    _add_json_flag(p_iv)
    p_iv.set_defaults(func=cmd_install_vnc_snap)

    # --- xcode ---
    p_xc = sub.add_parser("xcode", help="Manage versioned Xcode profiles, canary upgrades, and flag rules")
    xc_sub = p_xc.add_subparsers(dest="xc_cmd", required=True)

    p_xl = xc_sub.add_parser("list", help="List available Xcode profiles and active profile")
    _add_json_flag(p_xl)
    p_xl.set_defaults(func=cmd_xcode_list)

    p_xv = xc_sub.add_parser("verify", help="Verify SDKs, darwin-rt, and driver health for a profile")
    p_xv.add_argument("--profile", default=None)
    _add_json_flag(p_xv)
    p_xv.set_defaults(func=cmd_xcode_verify)

    p_xp = xc_sub.add_parser("pull", help="Pull SDKs, darwin-rt, and metadata from Mac Xcode into a new profile")
    p_xp.add_argument("--host", default="macmini")
    p_xp.add_argument("--xcode-path", default="/Applications/Xcode.app")
    p_xp.add_argument("--profile-name", default=None)
    p_xp.add_argument("--dest", type=Path, default=None)
    p_xp.add_argument("--platforms", default="ios,macos,iossim")
    p_xp.add_argument("--activate", action="store_true")
    _add_json_flag(p_xp)
    p_xp.set_defaults(func=cmd_xcode_pull)

    p_xx = xc_sub.add_parser("extract-xip", help="Offline extract Xcode.xip into a new versioned profile")
    p_xx.add_argument("--xip", required=True, type=Path)
    p_xx.add_argument("--profile-name", required=True, help="Target profile name under profiles/ (e.g. xcode-27.0)")
    p_xx.add_argument("--dest", type=Path, default=None)
    p_xx.add_argument("--platforms", default="ios,macos,iossim")
    p_xx.add_argument("--activate", action="store_true")
    _add_json_flag(p_xx)
    p_xx.set_defaults(func=cmd_xcode_extract_xip)

    p_xu = xc_sub.add_parser("use", help="Switch active Xcode profile (zero code change)")
    p_xu.add_argument("--name", required=True)
    _add_json_flag(p_xu)
    p_xu.set_defaults(func=cmd_xcode_use)

    p_xca = xc_sub.add_parser("canary", help="Run 5-sample Xcode upgrade canary regression suite")
    p_xca.add_argument("--profile", default=None)
    p_xca.add_argument("--host", default="macmini")
    p_xca.add_argument("--out-root", type=Path, default=None)
    p_xca.add_argument("--skip-mac", action="store_true")
    _add_json_flag(p_xca)
    p_xca.set_defaults(func=cmd_xcode_canary)

    p_xr = xc_sub.add_parser("rules", help="Inspect or append Apple private flag rules in rules/apple-flags.json")
    p_xr.add_argument("--show", action="store_true")
    p_xr.add_argument("--add-strip", default=None, help="Append exact flag to strip_flags")
    p_xr.add_argument("--add-strip-with-arg", default=None, help="Append flag taking 1 arg to strip_with_arg")
    p_xr.add_argument("--add-strip-prefix", default=None, help="Append prefix to strip_prefixes")
    _add_json_flag(p_xr)
    p_xr.set_defaults(func=cmd_xcode_rules)

    from xcross_sim_cli import register_sim_parser

    register_sim_parser(sub, _add_json_flag)
    return parser


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "ide":
        ide_launcher = _TOOLS_DIR / "xcross-ide" / "launch_ide.py"
        return subprocess.call([sys.executable, str(ide_launcher), *sys.argv[2:]])

    if len(sys.argv) >= 2 and sys.argv[1] in ("device", "debug", "instruments"):
        # Preserve the interactive terminal, the device CLI's --json envelope and exit codes.
        args = sys.argv[2:] if sys.argv[1] == "device" else sys.argv[1:]
        return subprocess.call([*_deploy_cmd(), *args])

    # Special-case `xcross lipo ...` so lipo flags like `-info`, `-create`, `-thin`
    # never collide with argparse option parsing, with or without `--json`.
    if len(sys.argv) >= 2 and sys.argv[1] == "lipo" and not any(x in ("-h", "--help") for x in sys.argv[2:]):
        raw = sys.argv[2:]
        as_json = "--json" in raw
        lipo_args = [x for x in raw if x != "--json" and x != "--"]
        ns = argparse.Namespace(json=as_json, lipo_args=lipo_args)
        return int(cmd_lipo(ns))

    parser = build_parser()
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
