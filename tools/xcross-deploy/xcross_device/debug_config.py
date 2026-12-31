"""Local debug configuration. File paths are relative to the JSON, CLI overrides to cwd."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any

from .doctor import repo_root

PATHS = {
    "ipa": "输入 IPA，可由 CI、项目取包工具或本地构建提供",
    "build_ipa": "原生工程编译输出的 IPA，与取包输入独立",
    "binary": "iOS arm64 主程序，和引擎、项目及 IPA 独立指定",
    "dsym": ".dSYM 目录或裸 DWARF 文件",
    "output": "stage 生成的待签 IPA",
    "signed_ipa": "已有开发签名的 IPA，供 install 使用",
    "baseline_app": "已安装调试版的原始元数据目录，含 Info.plist、签名清单和描述文件",
    "signed_app": "同一安装身份的新开发签名 .app，仅供 code-update 使用",
    "project": ".uproject、.xcodeproj 或 .xcworkspace",
    "engine_root": "含 Engine 的引擎根目录或 Engine 目录",
    "build_dir": "原生 Xcode 项目构建目录",
    "cwd": "fetch / build 工作目录",
    "ubt": "显式指定 UnrealBuildTool.exe 或 .dll",
    "dotnet": "显式指定 dotnet.exe",
    "llvm_bin": "LLVM bin 目录，lldb 和 dsymutil 可分别覆盖",
    "dsymutil": "Windows 主机上的 dsymutil.exe",
    "lldb": "调试用 lldb.exe",
    "python_home": "与 LLDB 嵌入式 Python 版本匹配的标准库根目录",
    "python_path": "包含 lldb 模块的 LLVM site-packages",
    "device_support": "匹配设备系统构建的 DeviceSupport 目录，内含 Symbols",
    "frameworks": "本地 Frameworks 目录",
    "sideloadly": "用户已安装的 Sideloadly.exe",
    "log": "非交互 LLDB 命令输出文件，需指定新路径",
}
TEXT = {
    "target": "工程中的构建目标",
    "configuration": "默认 UE Development，原生 Debug",
    "profile": "XCodeCross SDK profile 名称或路径",
    "bundle_id": "目标 App 的基础 Bundle ID",
    "installed_bundle_id": "签装后的完整 Bundle ID，指定后禁用后缀匹配",
    "executable": "预期 CFBundleExecutable",
    "build_number": "预期 CFBundleVersion，必须是字符串",
    "udid": "USB 设备 UDID，仅连接一台时可省略",
    "breakpoint": "文件:行号、C++ 符号或十六进制地址",
    "expect_function": "验证命中函数名包含这个字符串",
}
ARRAYS = ("fetch_command", "build_command", "build_args", "launch_args")
# Escape the complete named token, leaving unrelated braces (e.g. nested JSON) alone.
_PATH_TOKEN = re.compile(r"\{\{([a-z_]+)\}\}|\{([a-z_]+)\}")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="xcross debug", description="Windows iOS 取包、构建、签装和 LLDB 调试")
    p.add_argument("action", choices=(
        "plan", "fetch", "build", "symbols", "extract", "stage", "sideloadly", "install", "status",
        "code-update", "resources", "offline", "check", "attach", "smoke",
    ))
    p.add_argument("--config", type=Path, help="本地 JSON 配置，命令行参数优先")
    p.add_argument("--json", action="store_true", help="单个 JSON 结果，交互 attach 除外")
    p.add_argument("--dry-run", action="store_true", help="resources 或 code-update 仅离线检查")
    p.add_argument("--renew-profile", action="store_true", help="仅 code-update，允许同时更新同团队同权限的开发描述文件")
    p.add_argument("--frameworks-only", action="store_true", help="extract 仅展开框架，不写入 binary")
    p.add_argument("--foreground", action="store_true", help="smoke/attach 附加前请求把已有调试进程切回前台")
    for key, help_text in {**PATHS, **TEXT}.items():
        flags = ["--" + key.replace("_", "-")]
        if key == "breakpoint":
            flags.append("--break")
        p.add_argument(*flags, dest=key, help=help_text)
    p.add_argument("--allow-team-suffix", default=None, action=argparse.BooleanOptionalAction)
    p.add_argument("--source-map", nargs=2, action="append", metavar=("BUILD_PATH", "LOCAL_PATH"))
    p.add_argument("--timeout", type=float, help="批处理调试超时秒数，默认 300")
    return p


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{name} 必须是非空字符串")
    return value


def _path(base: Path, value: Any) -> Path:
    # Keep glob patterns and links visible to the resource validator.
    path = Path(os.path.expandvars(_string(value, "路径"))).expanduser()
    return (base / path).absolute()


def load_config(args: argparse.Namespace) -> dict[str, Any]:
    config: dict[str, Any] = {}
    base = Path.cwd()
    if args.config:
        base = args.config.absolute().parent
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            raise ValueError("配置根节点必须是 JSON 对象")
    valid = {*PATHS, *TEXT, *ARRAYS, "source_map", "resources", "allow_team_suffix", "timeout"}
    if unknown := set(config) - valid:
        raise ValueError(f"无法识别的配置项: {', '.join(sorted(unknown))}")
    if args.dry_run and args.action not in ("resources", "code-update"):
        raise ValueError("--dry-run 仅适用于 resources 或 code-update。使用 plan 预览配置。")
    if args.renew_profile and args.action != "code-update":
        raise ValueError("--renew-profile 仅适用于 code-update。")
    if args.frameworks_only and args.action != "extract":
        raise ValueError("--frameworks-only 仅适用于 extract。")
    if args.foreground:
        if args.action not in ("smoke", "attach"):
            raise ValueError("--foreground 仅适用于 smoke 或 attach。")
        config["foreground"] = True
    if args.json and args.action == "attach":
        raise ValueError("attach 是交互命令。自动验证请使用 smoke --json。")
    for key in (*PATHS, *TEXT, "allow_team_suffix", "timeout"):
        override = getattr(args, key)
        if override is not None:
            config[key] = override
        if key not in config:
            continue
        origin = Path.cwd() if override is not None else base
        if key in PATHS:
            config[key] = _path(origin, config[key])
        elif key in TEXT:
            value = _string(config[key], key)
            if key == "profile":
                candidate = _path(origin, value)
                if (
                    any(c in value for c in "\\/:") or value.lower().endswith(".json")
                    or (candidate / "profile.json").is_file()
                ):
                    config[key] = str(candidate)
    config.setdefault("cwd", base)
    if not isinstance(config.get("allow_team_suffix", False), bool):
        raise ValueError("allow_team_suffix 必须是布尔值")
    timeout = config.setdefault("timeout", 300)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout 必须是正数")

    maps = config.get("source_map", {})
    if not isinstance(maps, dict):
        raise ValueError("source_map 需要使用从编译路径到 Windows 目录的键值对")
    config["source_map"] = {_string(k, "source_map"): _path(base, v) for k, v in maps.items()}
    for remote, local in args.source_map or []:
        config["source_map"][_string(remote, "--source-map")] = _path(Path.cwd(), local)

    mappings = config.get("resources", [])
    if not isinstance(mappings, list):
        raise ValueError("resources 必须是数组")
    resources = []
    for entry in mappings:
        if not isinstance(entry, dict) or set(entry) != {"source", "destination"}:
            raise ValueError("每个资源映射均需要 source 和 destination")
        resources.append((_path(base, entry["source"]), _string(entry["destination"], "destination")))
    config["resources"] = resources

    # Substitute only path tokens. No shell, eval, environment secrets or in-config passwords.
    paths = {k: str(config[k]) for k in PATHS if k in config}
    paths.update(root=str(repo_root()), python=sys.executable)
    for key in ARRAYS:
        if key not in config:
            continue
        values = config[key]
        if not isinstance(values, list) or (not values and key.endswith("_command")):
            raise ValueError(f"{key} 需要独立的 argv 参数数组")

        def substitute(m: re.Match[str]) -> str:
            literal, name = m.groups()
            if literal is not None:
                return "{" + literal + "}"
            if name not in paths:
                raise ValueError(f"{key} 引用了未配置的路径 {m[0]}，如需原文请写成 {{{m[0]}}}。")
            return paths[name]

        config[key] = [_PATH_TOKEN.sub(substitute, _string(arg, key)) for arg in values]
    if config.get("build_command") and config.get("build_args"):
        raise ValueError("自定义 build_command 已包含完整参数，不要同时提供 build_args。")
    return config
