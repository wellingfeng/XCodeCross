"""Windows iOS debug entrypoint. Every stage is explicit and independently repeatable."""

from __future__ import annotations

import argparse
import asyncio
import subprocess
from pathlib import Path
from typing import Any

from .debug_build import make_symbols, run_step
from .debug_config import PATHS, load_config, parser
from .debug_package import device_image, stage_ipa, validate_symbols
from .errors import CommandResult, ExitCode, XCrossDeviceError, emit_error, emit_json
from .ipa_inspect import inspect_ipa_or_app
from .lldb_bridge import executable_path, live_session, select_usb
from .native_lldb import DebugTarget, execute_lldb, failure_details, offline_commands, verify_stop
from .session import app_debug_status, install_app


def _required(config: dict[str, Any], key: str) -> Any:
    if key not in config:
        raise ValueError(f"缺少 {key}，请在配置中指定或传 --{key.replace('_', '-')}。")
    return config[key]


def _llvm_tool(c: dict[str, Any], tool: str) -> Path | None:
    if tool in c:
        return c[tool]
    if "llvm_bin" in c:
        if not c["llvm_bin"].is_dir():
            raise FileNotFoundError(f"找不到 LLVM 目录: {c['llvm_bin']}")
        candidate = c["llvm_bin"] / (tool + ".exe")
        if candidate.is_file():
            return candidate
    return None


def _input_ipa(args: argparse.Namespace, c: dict[str, Any]) -> Path:
    """Prefer explicit options, then use the same order within JSON defaults."""
    keys = {
        "sideloadly": ("output", "ipa", "build_ipa"),
        "install": ("signed_ipa", "ipa"),
    }.get(args.action, ("ipa", "build_ipa"))
    for key in keys:
        if getattr(args, key) is not None:
            return c[key]
    return _required(c, next((key for key in keys if key in c), "ipa"))


def _target(c: dict[str, Any], action: str) -> tuple[DebugTarget, str]:
    runtime = DebugTarget(
        lldb=_llvm_tool(c, "lldb"),
        python_home=c.get("python_home"),
        python_path=c.get("python_path"),
    )
    if action == "check":
        return runtime, ""
    binary = _required(c, "binary")
    info = validate_symbols(binary, c.get("dsym"))
    for directory in c["source_map"].values():
        if not directory.is_dir():
            raise FileNotFoundError(f"source_map 目录不存在: {directory}")
    if action != "offline":
        if "frameworks" in c and not c["frameworks"].is_dir():
            raise FileNotFoundError(f"frameworks 目录不存在: {c['frameworks']}")
        runtime.frameworks = c.get("frameworks")
        runtime.device_support = c.get("device_support")
    runtime.binary = binary
    runtime.dwarf = Path(info["dwarf"]) if info["dwarf"] else None
    runtime.source_map = c["source_map"]
    return runtime, info["uuid"]


def _app_id(c: dict[str, Any]) -> str:
    return c.get("installed_bundle_id") or _required(c, "bundle_id")


async def _app(c: dict[str, Any], udid: str) -> dict[str, Any]:
    return await app_debug_status(
        _app_id(c), udid, executable=c.get("executable"), build=c.get("build_number"),
        allow_suffix=c.get("allow_team_suffix", False) and not c.get("installed_bundle_id"),
    )


async def _resources(c: dict[str, Any], dry_run: bool) -> dict[str, Any]:
    from .resource_sync import sync_resources

    if not c["resources"]:
        raise ValueError("请在本地 JSON 中提供 resources 映射。")
    bundle = _app_id(c)
    udid = ""
    if not dry_run:
        udid = await select_usb(c.get("udid"))
        app = await _app(c, udid)
        executable_path(app)
        bundle = app["bundle_id"]
    return await sync_resources(bundle, c["resources"], udid=udid, dry_run=dry_run)


async def _debug(action: str, c: dict[str, Any], quiet: bool) -> dict[str, Any]:
    target, uid = _target(c, action)
    breakpoint: str = _required(c, "breakpoint") if action in ("offline", "smoke") else c.get("breakpoint", "")
    options: dict[str, Any] = {"timeout": c["timeout"], "out": c.get("log"), "echo": not quiet}
    if action == "offline":
        result = await execute_lldb(target, offline_commands(target, breakpoint), **options)
    else:
        target.runtime()
        udid = await select_usb(c.get("udid"))
        app = None if action == "check" else await _app(c, udid)
        result = await live_session(
            target, udid, app, [breakpoint] if breakpoint else [], interactive=action == "attach",
            launch_args=c.get("launch_args"), foreground=c.get("foreground", False), **options,
        )
    if result["returncode"] or (action != "attach" and not result.get("report")):
        raise XCrossDeviceError(
            "LLDB 运行失败或未返回验证结果。",
            hint="检查 LLDB 内嵌的 Python 版本、python_home、python_path 和设备支持文件。",
            details=failure_details(result),
        )
    if action == "check" and not result["report"].get("connected"):
        raise XCrossDeviceError("未连接 iOS debugserver。请先执行 xcross device prepare。")
    if action in ("offline", "smoke"):
        verify_stop(result["report"], uid, breakpoint, c.get("expect_function"), result.get("pid"))
    # Batch output is available through --log. Keep machine-readable results concise.
    for k in ("stdout_tail", "stderr_tail", "remote_app_path"):
        result.pop(k, None)
    return result


async def dispatch(args: argparse.Namespace, c: dict[str, Any]) -> dict[str, Any]:
    action = args.action
    if action == "plan":
        return {
            "paths": {k: {"path": str(c[k]), "exists": c[k].exists()} for k in PATHS if k in c},
            "source_map": {k: str(v) for k, v in c["source_map"].items()},
            "fetch_command": bool(c.get("fetch_command")),
            "build_command": bool(c.get("build_command")),
            "bundle_id": c.get("installed_bundle_id") or c.get("bundle_id"),
            "breakpoint": c.get("breakpoint"),
            "resource_mappings": len(c["resources"]),
        }
    if action in ("fetch", "build"):
        return run_step(action, c, args.json)
    if action == "symbols":
        binary = _required(c, "binary")
        return make_symbols(binary, c.get("dsym", Path(str(binary) + ".dSYM")), _llvm_tool(c, "dsymutil"))
    if action == "extract":
        from .debug_package import extract_debug_files

        return extract_debug_files(
            _input_ipa(args, c), None if args.frameworks_only else c.get("binary"),
            c.get("frameworks"), c.get("dsym"),
        )
    if action == "stage":
        return stage_ipa(
            _input_ipa(args, c), _required(c, "output"), binary=c.get("binary"),
            dsym=c.get("dsym"), bundle_id=c.get("bundle_id"),
        )
    if action == "sideloadly":
        exe = _required(c, "sideloadly")
        ipa = _input_ipa(args, c)
        if not exe.is_file() or not ipa.is_file() or ipa.suffix.lower() != ".ipa":
            raise FileNotFoundError("请检查 sideloadly 可执行文件和待签 IPA 路径。")
        # Interactive handoff only. Never inspect credentials, claim installation or press Retry.
        subprocess.Popen([str(exe), str(ipa)], cwd=exe.parent)
        return {"state": "waiting_for_user", "ipa": str(ipa), "next": "在 Sideloadly 完成签装后运行 status。"}
    if action == "code-update":
        from .code_update import update_code

        baseline = _required(c, "baseline_app")
        signed = _required(c, "signed_app")
        bundle = _required(c, "installed_bundle_id")
        local = validate_symbols(_required(c, "binary"), _required(c, "dsym"))
        udid = c.get("udid") if args.dry_run else await select_usb(c.get("udid"))
        return await update_code(
            baseline, signed, bundle, udid, dry_run=args.dry_run, expected_uuid=local["uuid"],
            renew_profile=args.renew_profile,
        )
    if action == "install":
        ipa = _input_ipa(args, c)
        udid = await select_usb(c.get("udid"))
        info = inspect_ipa_or_app(ipa, target_udid=udid)
        if not info.get("debuggable"):
            raise XCrossDeviceError(
                "请使用匹配设备、允许调试的开发签名 IPA。", code=ExitCode.SIGNING_ERROR,
                details={"issues": info["issues"], "warnings": info["warnings"]},
            )
        expected = c.get("installed_bundle_id") or c.get("bundle_id")
        if expected and expected != info["bundle_id"]:
            raise ValueError("安装包 ID 与配置不符，请核对 installed_bundle_id。")
        for key, field in (("build_number", "build"), ("executable", "executable")):
            if key in c and (info.get(field) is None or str(info[field]) != c[key]):
                raise ValueError(f"安装包与配置的 {key} 不符，已取消安装。")
        if c.get("binary"):
            uid = validate_symbols(c["binary"], c.get("dsym"))["uuid"]
            if device_image(info["macho"], str(ipa))["uuid"] != uid:
                raise ValueError("签名 IPA 主程序与本地 binary 的 UUID 不一致。")
        await install_app(ipa, udid=udid, verify=False, clean=False)
        installed = await app_debug_status(
            info["bundle_id"], udid, executable=info["executable"], build=info.get("build") or None,
        )
        executable_path(installed)
        return installed
    if action == "status":
        return await _app(c, await select_usb(c.get("udid")))
    if action == "resources":
        return await _resources(c, args.dry_run)
    return await _debug(action, c, args.json)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        config = load_config(args)
        data = asyncio.run(dispatch(args, config))
    except KeyboardInterrupt:
        return 130
    except XCrossDeviceError as exc:
        return emit_error(exc, args.json)
    except ModuleNotFoundError as exc:
        return emit_error(XCrossDeviceError(
            f"缺少 Python 模块 {exc.name}", hint="请在 tools/xcross-deploy/.venv 安装 pymobiledevice3 11.x。",
        ), args.json)
    except Exception as exc:
        return emit_error(XCrossDeviceError(f"{type(exc).__name__}: {exc}"), args.json)
    result = CommandResult(ok=True, command=f"debug {args.action}", data=data)
    if args.json:
        emit_json(result.to_dict())
    else:
        emit_json(data)
    return result.exit_code
