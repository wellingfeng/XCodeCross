"""Windows 直连已信任的 iPhone，零配置探测、整机/应用性能录制或取回 Metal 跟踪。"""

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from ..errors import XCrossDeviceError
from . import gpu_counters

INSTRUMENTS_TEMPLATES: dict[str, dict[str, object]] = {
    "time-profiler": {
        "displayName": "Time Profiler",
        "description": "CPU 调用栈定时采样 + 线程调度 + 应用卡顿检测",
        "processFlags": ("schedule",),
        "deviceFlags": ("hangs",),
    },
    "cpu-profiler": {
        "displayName": "CPU Profiler",
        "description": "CPU 调用栈采样 + 硬件 PMU 计数器与线程调度",
        "processFlags": ("schedule",),
        "deviceFlags": ("cpu_counters",),
    },
    "cpu-counters": {
        "displayName": "CPU Counters",
        "description": "硬件 PMU 计数器（Cycles/Instructions/Branch/Cache）与设备原生 Recount 分析",
        "processFlags": (),
        "deviceFlags": ("cpu_counters",),
    },
    "activity-monitor": {
        "displayName": "Activity Monitor",
        "description": "进程 CPU/内存/磁盘/网络/能耗评分 + 设备图形指标",
        "processFlags": ("gauges",),
        "deviceFlags": (),
    },
    "system-trace": {
        "displayName": "System Trace",
        "description": "线程调度、BSD/Mach 系统调用、VM 缺页异常与卡顿检测",
        "processFlags": ("schedule",),
        "deviceFlags": ("syscalls", "vm_faults", "hangs"),
    },
    "metal-system-trace": {
        "displayName": "Metal System Trace",
        "description": "Metal/AGX 硬件管线、FramePacing、Hitches 与 GPU 计数器",
        "processFlags": (),
        "deviceFlags": ("metal_trace", "frame_pacing", "hitches", "gpu_counters"),
    },
    "gpu-counters": {
        "displayName": "GPU Counters",
        "description": "DTGPUService 原始硬件计数器 + 13 类 Xcode Instruments 派生 GPU 指标",
        "processFlags": (),
        "deviceFlags": ("gpu_counters",),
    },
    "animation-hitches": {
        "displayName": "Animation Hitches",
        "description": "ProMotion 动态刷新率 VSync、CA Server Render、掉帧分级与卡顿检测",
        "processFlags": (),
        "deviceFlags": ("hitches", "frame_pacing", "hangs"),
    },
    "power-profiler": {
        "displayName": "Power Profiler",
        "description": "整机功耗、热状态、屏幕亮度、StateReporting 与能耗评分",
        "processFlags": ("gauges",),
        "deviceFlags": ("power_profiler", "thermal"),
    },
    "game-performance": {
        "displayName": "Game Performance",
        "description": "GPU 计数器 + Metal Trace + Hitches + FramePacing + CPU PMC + 功耗/热状态",
        "processFlags": ("gauges", "schedule"),
        "deviceFlags": (
            "gpu_counters",
            "metal_trace",
            "hitches",
            "frame_pacing",
            "cpu_counters",
            "power_profiler",
            "thermal",
            "hangs",
        ),
    },
    "network": {
        "displayName": "Network",
        "description": "进程网络流量计数 + CFNetwork HTTP Transaction 结构化指标（不保存 URL/头）",
        "processFlags": ("gauges",),
        "deviceFlags": ("http_trace",),
    },
    "hangs": {
        "displayName": "App Hangs",
        "description": "RunLoop 微卡顿(>=250ms)、卡顿(>=500ms)与严重卡顿(>=2000ms)检测",
        "processFlags": ("schedule",),
        "deviceFlags": ("hangs", "hitches"),
    },
    "all": {
        "displayName": "All Instruments",
        "description": "全量 Instruments 等价采集：全部设备级与进程级指标通道",
        "processFlags": ("gauges", "schedule"),
        "deviceFlags": (
            "power_profiler",
            "thermal",
            "hitches",
            "metal_trace",
            "frame_pacing",
            "raw_ktrace",
            "gpu_counters",
            "cpu_counters",
            "syscalls",
            "vm_faults",
            "hangs",
            "http_trace",
        ),
    },
}


def _format_table(headers: list[str], rows: list[list[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))
    return "\n".join(lines)


def parser():
    ap = argparse.ArgumentParser(prog="xcross instruments", description=__doc__)
    commands = ap.add_subparsers(dest="command", required=True)

    conn = argparse.ArgumentParser(add_help=False)
    conn.add_argument("--udid", help="多台设备或指定无线配对记录时指定 UDID")
    conn.add_argument(
        "--wireless",
        action="store_true",
        help="通过已配对的 Apple RemotePairing 无线 RSD 隧道连接（无需 USB，适合拔线后的正式 Power Profiler）",
    )
    conn.add_argument(
        "--remote-address",
        metavar="HOST:PORT",
        help="可选，指定已配对设备的无线 RSD 地址 host:port 或 [ipv6]:port（隐含 --wireless）",
    )

    target = argparse.ArgumentParser(add_help=False, parents=[conn])
    target.add_argument(
        "--config",
        type=Path,
        help="可选，xcross debug 的本地 JSON 配置（校验构建并启用本地符号化）",
    )
    target.add_argument("--bundle-id", help="无需 --config，直接按完整 Bundle ID 指定目标应用")
    target.add_argument("--out", type=Path, help="新输出目录，默认写入当前目录的 xcross-runs")

    record = commands.add_parser("record", parents=[target], help="录制整机或指定应用的性能指标和 CPU 调用栈")
    record.add_argument("--pid", type=int, help="无需 --config，直接按运行中的 PID 附加采集")
    record.add_argument(
        "--system",
        "--all-processes",
        dest="system",
        action="store_true",
        help="整机设备级采集（GPU、CA 帧率、Power Profiler、Thermal、Hitches、Metal Trace、ktrace），无需指定 App",
    )
    record.add_argument("--binary", type=Path, help="可选（配合 --bundle-id / --pid），用于调用栈符号化的 arm64 主程序")
    record.add_argument("--dsym", type=Path, help="可选（配合 --bundle-id / --pid），与 --binary 匹配的 dSYM 路径")
    record.add_argument("--device-support", type=Path, help="可选，包含 Symbols 的 DeviceSupport 构建号目录")
    record.add_argument("--seconds", type=int, default=12, choices=range(3, 61), metavar="3..60")
    record.add_argument(
        "--sample-ms", choices=[1, 2, 5, 10], default=5, type=int, help="CPU 栈采样间隔，单位毫秒"
    )
    record.add_argument("--counters-only", action="store_true", help="只采指标，无需二进制、符号或 LLVM")
    record.add_argument("--gauges", action="store_true", help="附加目标进程的网络流量计数与能耗评分")
    record.add_argument(
        "--schedule", action="store_true", help="录制开始时已存在的目标线程在各核的执行和就绪区间"
    )
    record.add_argument(
        "--metal-hud", action="store_true", help="仅提取目标 Metal HUD 的数值日志，冷启动时传入 HUD 开关"
    )
    record.add_argument(
        "--power-profiler",
        action="store_true",
        help="通过 ActivityTraceTap 采集 PerfPowerMetricMonitor 功耗/热状态/亮度与 StateReporting signpost",
    )
    record.add_argument(
        "--thermal", action="store_true", help="通过 kdebug (0x2b,0x65,0x3) 采集设备热压力等级变化"
    )
    record.add_argument(
        "--hitches",
        action="store_true",
        help="通过 kdebug (0x31,0xca) 采集 Core Animation VSync、Render 区间与 Animation Hitches 分级",
    )
    record.add_argument(
        "--metal-trace",
        action="store_true",
        help="通过 kdebug (0x85,*) 采集 Metal CmdBuffer/Encoder、IOGPU 与 AGX Vertex/Fragment/Compute Kick",
    )
    record.add_argument(
        "--frame-pacing",
        action="store_true",
        help="采集 com.apple.FramePacing / CAMetalLayer signpost，冷启动(--launch)时注入 FramePacing 环境变量",
    )
    record.add_argument(
        "--raw-ktrace",
        action="store_true",
        help="录制结束后额外抓取一次精简 .ktrace v3 (0x55aa0300) 头与硬件/IOKit 元数据摘要",
    )
    record.add_argument(
        "--template",
        choices=sorted(INSTRUMENTS_TEMPLATES.keys()),
        help="按 Xcode Instruments 模板预设一键开启对应功能分类（如 cpu-counters、gpu-counters、metal-system-trace、system-trace、game-performance、all）",
    )
    record.add_argument(
        "--gpu-counters",
        action="store_true",
        help="通过 DTGPUService 采集 GPU 硬件元数据、原始计数器与 13 类 Instruments 派生 GPU 指标（支持 G13..G20+ 及传统 RDE GPU）",
    )
    record.add_argument(
        "--gpu-profile",
        "--gpu-counter-set",
        dest="gpu_profile",
        choices=list(gpu_counters.GPU_PROFILE_MODES),
        default="auto",
        help="GPU 计数器采样档位：auto、one-pass(P13)、ray-tracing(P14)、shader-timeline(P14)、legacy-rde、shader-profiler",
    )
    record.add_argument(
        "--aps-config",
        type=Path,
        help="可选，覆盖内置 APS 配置（JSON 或 plist），配合 --gpu-counters 传入 configureAPS:/setAPSCounterConfig:",
    )
    record.add_argument(
        "--cpu-counters",
        action="store_true",
        help="通过 CoreProfileSessionTap 采集硬件 CPU PMU 计数器（PERF_KPC_Data）并动态计算 IPC/CPI/Cache/Recount 指标（无需 --binary/--dsym，支持整机与单进程）",
    )
    record.add_argument(
        "--pmc-events",
        help="可选，逗号分隔的自定义硬件 PMU 事件名（自动按当前连接设备的 kpepDatabase 解析，隐含 --cpu-counters）",
    )
    record.add_argument(
        "--cpu-counter-mode",
        help="可选，按设备原生 allAnalysisModes 选择 Recount 分析模式（如 bottlenecks、delivery、processing、instruction_mix、l1d_metrics，隐含 --cpu-counters）",
    )
    record.add_argument(
        "--cpu-pmi",
        nargs="?",
        const=1_000_000,
        type=int,
        metavar="CYCLES",
        help="使用硬件 PMU 中断(PMI, tk=2)替代定时栈采样；可选指定周期阈值，默认 1000000",
    )
    record.add_argument(
        "--pmc-event",
        default="CORE_ACTIVE_CYCLE",
        help="配合 --cpu-pmi 使用的硬件 PMU 事件助记符，默认 CORE_ACTIVE_CYCLE（未知芯片自动回退设备默认周期事件）",
    )
    record.add_argument(
        "--recount-mode",
        help="可选的 Recount 分析模式名称（配合 --cpu-pmi 或 --cpu-counters，例如 bottlenecks）",
    )
    record.add_argument(
        "--syscalls",
        action="store_true",
        help="通过 kdebug (0x04,0x0c / 0x01,0x0c) 采集 BSD/Mach 系统调用统计（System Trace）",
    )
    record.add_argument(
        "--vm-faults",
        action="store_true",
        help="通过 kdebug (0x01,0x30) 采集虚拟内存缺页分类与耗时（System Trace）",
    )
    record.add_argument(
        "--hangs",
        action="store_true",
        help="通过 kdebug (0x21,0x11) 检测 CFRunLoop 微卡顿(>=250ms)/卡顿(>=500ms)/严重卡顿(>=2000ms)",
    )
    record.add_argument(
        "--http-trace",
        action="store_true",
        help="通过 ActivityTraceTap 采集 CFNetwork HTTP Transaction 结构化指标（仅保留数值，不记录 URL/Header）",
    )
    record.add_argument("--ane", action="store_true", help="通过 kdebug (0x06,0x1b / 0x2b,0x24) 采集 Apple Neural Engine 活动统计")
    record.add_argument("--gcd", action="store_true", help="通过 kdebug (0x2e,0x02) 采集 GCD/libdispatch 队列调度统计")
    record.add_argument("--dyld", action="store_true", help="通过 kdebug (0x1f,0x07 / 0x1f,0x08) 采集 dyld 动态加载活动统计")
    record.add_argument(
        "--all-telemetry",
        action="store_true",
        help="一键开启全部扩展遥测（整机模式自动启用全部设备级通道；进程模式额外含 gauges/schedule）",
    )
    record.add_argument("--foreground", action="store_true", help="请求已运行的应用回到前台，保留 PID")
    record.add_argument("--launch", action="store_true", help="仅在应用未运行时启动")
    record.add_argument("--symbolizer", type=Path, help="llvm-symbolizer 路径，默认查找 llvm_bin 和环境")

    probe = commands.add_parser(
        "probe",
        parents=[conn],
        help="只读探测已连接 iPhone 的 Instruments 服务能力、GPU 信息与 CPU PMU/KPEP 目录（无需 --config）",
    )
    probe.add_argument("--out", type=Path, help="可选，将完整 probe.json 保存到新目录")

    counters = commands.add_parser(
        "counters",
        parents=[conn],
        help="发现当前连接 iPhone/iPad 的 CPU PMU 事件、Recount 模式、GPU 13 类派生计数器与 Instruments 模板分类",
    )
    counters.add_argument(
        "--category",
        choices=["all", "cpu", "gpu", "templates"],
        default="all",
        help="过滤展示范围：all（默认）、cpu、gpu 或 templates（可完全离线查看）",
    )
    counters.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    apps = commands.add_parser(
        "apps", parents=[conn], help="只读列出设备上已安装应用的 Bundle ID 与可执行文件名（无需 --config）"
    )
    apps.add_argument("--all", dest="include_system", action="store_true", help="包含系统内置应用")
    apps.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    procs = commands.add_parser(
        "processes", parents=[conn], help="只读列出设备上正在运行的进程 PID 与应用标识（无需 --config）"
    )
    procs.add_argument("--apps-only", action="store_true", help="仅显示前台/后台应用进程")
    procs.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    vm = commands.add_parser("vm", parents=[target], help="单独采集 VM 区域分类，可能短暂停顿")
    vm.add_argument("--pid", type=int, help="无需 --config，直接指定运行中的 PID")
    vm.add_argument(
        "--interval",
        type=int,
        choices=range(1, 61),
        metavar="1..60",
        help="间隔指定秒数再取一次快照，比较同一进程",
    )

    leaks = commands.add_parser(
        "leaks", parents=[target], help="手动扫描运行进程的堆，仅保存泄漏计数，可能暂停应用"
    )
    leaks.add_argument("--pid", type=int, help="无需 --config，直接指定运行中的 PID")

    alloc = commands.add_parser(
        "allocations", parents=[target], help="显式冷启动并汇总堆分配，已有进程时拒绝"
    )
    alloc.add_argument("--launch", required=True, action="store_true", help="允许带分配跟踪环境启动应用")
    alloc.add_argument("--seconds", metavar="1..30", type=int, choices=range(1, 31), default=5)

    metal = commands.add_parser(
        "metal", parents=[target], help="列出、取回 .gputrace，或显式请求 UE 冷启动抓帧"
    )
    metal.add_argument("action", choices=["list", "pull", "capture"])
    metal.add_argument("--name", help="pull 指定 list 中完整的文件名，不含目录")
    where = metal.add_mutually_exclusive_group()
    where.add_argument("--project", help="UE 项目名，默认使用可执行文件名")
    where.add_argument("--directory", help="目标 App 沙盒内的目录，例如 Documents/Captures")

    replay = commands.add_parser("export", help="离线重新生成旧版或当前版本的录制报告")
    replay.add_argument("capture", type=Path, help="已有的 capture.json")
    replay.add_argument("--out", type=Path, help="新输出目录")
    return ap


def _validate_args(cli: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    from .target import parse_remote_address

    if getattr(args, "remote_address", None):
        try:
            parse_remote_address(args.remote_address)
        except ValueError as exc:
            cli.error(str(exc))

    if args.command in ("record", "vm", "leaks", "allocations", "metal"):
        selectors = [
            bool(getattr(args, "config", None)),
            bool(getattr(args, "bundle_id", None)),
            getattr(args, "pid", None) is not None,
            bool(getattr(args, "system", False)),
        ]
        if sum(selectors) == 0:
            hint = (
                "--config、--bundle-id、--pid 或 --system"
                if args.command == "record"
                else ("--config、--bundle-id 或 --pid" if args.command in ("vm", "leaks") else "--config 或 --bundle-id")
            )
            cli.error(f"请指定一个目标：{hint}")
        if sum(selectors) > 1:
            cli.error("--config、--bundle-id、--pid 与 --system 互斥，请只指定一个目标")
        if getattr(args, "pid", None) is not None and args.pid <= 0:
            cli.error("--pid 必须是正整数")

    if args.command == "metal":
        if getattr(args, "wireless", False) or getattr(args, "remote_address", None):
            cli.error("metal 子命令依赖 USB 沙盒访问，不支持 --wireless 或 --remote-address")
        if (args.action == "pull") != bool(args.name) or (args.action == "list" and args.out):
            cli.error("仅 pull 需要 --name，list 无需 --out")

    if args.command == "record":
        if args.cpu_pmi is not None and args.cpu_pmi < 10_000:
            cli.error("--cpu-pmi 阈值不能小于 10000")
        if args.system:
            if args.launch or args.foreground:
                cli.error("--system 整机模式不支持 --launch 或 --foreground")
            if args.cpu_pmi is not None or args.binary or args.dsym:
                cli.error("--system 整机模式不支持主程序调用栈或 PMI 采样，请改用 --bundle-id、--pid 或 --config")
            if args.gauges or args.schedule or args.metal_hud:
                cli.error("--system 整机模式不支持单进程 --gauges / --schedule / --metal-hud；整机全开请使用 --system --all-telemetry")
            args.counters_only = True
        elif args.config is None:
            if args.pid is not None and (args.launch or args.foreground):
                cli.error("--pid 模式仅附加已运行进程，不能配合 --launch 或 --foreground")
            if bool(args.binary) != bool(args.dsym):
                cli.error("请同时提供 --binary 和 --dsym，或省略两者以指标模式运行")
            if not args.binary and not args.dsym:
                if args.cpu_pmi is not None and not args.counters_only:
                    cli.error("使用 --cpu-pmi 采集调用栈需要 --config 或同时提供 --binary 和 --dsym")
                args.counters_only = True
        if (getattr(args, "wireless", False) or getattr(args, "remote_address", None)) and args.metal_hud:
            cli.error("--metal-hud 当前仅支持 USB 连接")
        if getattr(args, "pmc_events", None) or getattr(args, "cpu_counter_mode", None):
            args.cpu_counters = True
        if getattr(args, "gpu_profile", "auto") != "auto":
            args.gpu_counters = True
        tpl_name = getattr(args, "template", None)
        if tpl_name:
            tpl = INSTRUMENTS_TEMPLATES[tpl_name]
            for flag in tpl.get("deviceFlags", ()):
                setattr(args, str(flag), True)
            if not args.system:
                for flag in tpl.get("processFlags", ()):
                    setattr(args, str(flag), True)
        if getattr(args, "all_telemetry", False):
            device_flags = (
                "power_profiler",
                "thermal",
                "hitches",
                "metal_trace",
                "frame_pacing",
                "raw_ktrace",
                "gpu_counters",
                "cpu_counters",
                "syscalls",
                "vm_faults",
                "hangs",
                "http_trace",
            )
            process_flags = () if args.system else ("gauges", "schedule")
            for flag in (*process_flags, *device_flags):
                setattr(args, flag, True)


def main(argv):
    from . import heap, metal, pmi, record, target, timeline, vm

    cli = parser()
    args = cli.parse_args(argv)
    _validate_args(cli, args)

    read_only_no_out = args.command in ("probe", "counters", "apps", "processes")
    if not read_only_no_out and args.command != "metal" and not args.out:
        args.out = Path.cwd() / "xcross-runs" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    elif args.command == "metal" and args.action != "list" and not args.out:
        args.out = Path.cwd() / "xcross-runs" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    if getattr(args, "out", None) and args.out.exists():
        cli.error("输出已存在，请指定新目录")
    level = logging.root.manager.disable
    try:
        # DVT diagnostics may contain information outside the selected application.
        logging.disable(logging.ERROR)
        remote_addr = target.parse_remote_address(getattr(args, "remote_address", None))
        wireless = bool(getattr(args, "wireless", False) or remote_addr is not None)

        if args.command == "probe":
            info = asyncio.run(
                asyncio.wait_for(
                    pmi.probe_device(args.udid, wireless=wireless, remote_address=remote_addr), timeout=45
                )
            )
            if args.out:
                args.out.mkdir(parents=True, exist_ok=False)
                (args.out / "probe.json").write_text(
                    json.dumps(info, ensure_ascii=False, indent=2), encoding="utf8"
                )
                print("已保存", args.out)
            else:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        if args.command == "counters":
            cat = args.category
            payload: dict[str, object] = {}
            if cat in ("all", "templates"):
                payload["templates"] = [
                    {
                        "name": name,
                        "displayName": spec["displayName"],
                        "description": spec["description"],
                        "deviceFlags": list(spec.get("deviceFlags", ())),
                        "processFlags": list(spec.get("processFlags", ())),
                    }
                    for name, spec in INSTRUMENTS_TEMPLATES.items()
                ]
            if cat in ("all", "cpu", "gpu"):
                info = asyncio.run(
                    asyncio.wait_for(
                        pmi.probe_device(args.udid, wireless=wireless, remote_address=remote_addr), timeout=45
                    )
                )
                payload["device"] = info.get("device", {})
                if cat in ("all", "cpu"):
                    payload["cpu"] = {
                        "silicon": info.get("silicon", {}),
                        "kpep": info.get("kpep", {}),
                        "analysisModes": info.get("analysisModes", []),
                        "recountSubmodes": info.get("recountSubmodes", []),
                    }
                if cat in ("all", "gpu"):
                    payload["gpu"] = {
                        "devices": info.get("gpuInfo", []),
                        "profileModes": list(gpu_counters.GPU_PROFILE_MODES),
                        "catalog": info.get("gpuCatalog", {}),
                    }
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                if "device" in payload:
                    dev = payload["device"]
                    print(
                        f"设备: {dev.get('productType') or 'iOS Device'}  iOS {dev.get('ios') or '?'} ({dev.get('osbuild') or '?'})  [{dev.get('transport') or ''}]"
                    )
                if "cpu" in payload:
                    cpu = payload["cpu"]
                    sil = cpu.get("silicon") or {}
                    kp = cpu.get("kpep") or {}
                    print(
                        f"\n[CPU 硬件 PMU] 平台={sil.get('platform') or '?'}  芯片={sil.get('marketingName') or kp.get('marketingName') or '?'}  "
                        f"固定计数器={kp.get('fixedCounterCount', '?')}  可配置计数器={kp.get('configCounterCount', '?')}  "
                        f"KPEP事件数={kp.get('eventCount', 0)}  默认周期事件={kp.get('defaultCycleEvent') or '?'}"
                    )
                    recounts = cpu.get("recountSubmodes") or []
                    if recounts:
                        rows = [
                            [
                                str(m.get("name") or ""),
                                str(m.get("group") or ""),
                                str(m.get("displayName") or ""),
                                str(m.get("metricCount", 0)),
                                "yes" if m.get("supportedOnDevice", True) else "no",
                            ]
                            for m in recounts
                        ]
                        print(_format_table(["RECOUNT MODE", "GROUP", "DISPLAY NAME", "METRICS", "SUPPORTED"], rows))
                if "gpu" in payload:
                    gpu_sec = payload["gpu"]
                    devs = gpu_sec.get("devices") or []
                    g0 = devs[0] if devs else {}
                    gcat = gpu_sec.get("catalog") or {}
                    print(
                        f"\n[GPU 硬件计数器] {g0.get('deviceName') or '?'}  "
                        f"Profiles={g0.get('supportedCounterProfiles') or []}  "
                        f"可选档位={', '.join(gpu_sec.get('profileModes') or [])}"
                    )
                    print(
                        f"  派生计数器库: {gcat.get('derivedFormulaCount', 0)} 项已验证公式 / {gcat.get('categoryCount', 0)} 个 Xcode Instruments 功能分类"
                    )
                    cats = gcat.get("categories") or []
                    if cats:
                        rows = [
                            [
                                str(c.get("name") or ""),
                                str(c.get("counterCount", 0)),
                            ]
                            for c in cats
                        ]
                        print(_format_table(["INSTRUMENTS GPU CATEGORY", "COUNTERS"], rows))
                if "templates" in payload:
                    print("\n[Instruments 模板预设] (--template <name>)")
                    rows = [
                        [str(t["name"]), str(t["displayName"]), str(t["description"])]
                        for t in payload["templates"]
                    ]
                    print(_format_table(["TEMPLATE", "INSTRUMENTS EQUIVALENT", "DESCRIPTION"], rows))
            return 0
        if args.command == "apps":
            rows = asyncio.run(
                asyncio.wait_for(
                    target.list_installed_apps(
                        args.udid,
                        include_system=args.include_system,
                        wireless=wireless,
                        remote_address=remote_addr,
                    ),
                    timeout=35,
                )
            )
            if args.as_json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("未发现匹配的应用。")
            else:
                table = [
                    [
                        r["bundleId"],
                        r["name"] or "-",
                        r["executable"] or "-",
                        "yes" if r["debuggable"] is True else ("no" if r["debuggable"] is False else "-"),
                        "yes"
                        if r["metalCaptureEnabled"] is True
                        else ("no" if r["metalCaptureEnabled"] is False else "-"),
                    ]
                    for r in rows
                ]
                print(_format_table(["BUNDLE ID", "NAME", "EXECUTABLE", "DEBUG", "METAL"], table))
            return 0
        if args.command == "processes":
            rows = asyncio.run(
                asyncio.wait_for(
                    target.list_running_processes(
                        args.udid,
                        apps_only=args.apps_only,
                        wireless=wireless,
                        remote_address=remote_addr,
                    ),
                    timeout=35,
                )
            )
            if args.as_json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            elif not rows:
                print("未发现匹配的运行中进程。")
            else:
                table = [
                    [
                        str(r["pid"]),
                        "app" if r["isApplication"] else "sys",
                        r["name"] or "-",
                        r["bundleId"] or "-",
                    ]
                    for r in rows
                ]
                print(_format_table(["PID", "KIND", "NAME", "BUNDLE ID"], table))
            return 0
        if args.command == "export":
            data = json.loads(args.capture.read_text(encoding="utf-8-sig"))
            if data.get("samples") and not data.get("stackFormat"):
                warning = "早期录制可能把返回地址计作栈根。请重新录制以验证调用关系。"
                if warning not in data.setdefault("warnings", []):
                    data["warnings"].append(warning)
                print(warning, file=sys.stderr)
            timeline.save(data, args.out)
        elif args.command == "metal":
            asyncio.run(metal.main(args))
            return 0
        elif args.command == "vm":
            asyncio.run(asyncio.wait_for(vm.run(args), timeout=90 + (args.interval or 0)))
        elif args.command in ("leaks", "allocations"):
            asyncio.run(asyncio.wait_for(heap.run(args), timeout=120))
        else:
            record.run(args)
        print("已保存", args.out)
        return 0
    except KeyboardInterrupt:
        return 130
    except XCrossDeviceError as exc:
        print(exc.message, file=sys.stderr)
        return exc.code
    except ImportError as exc:
        print(f"缺少 {exc.name}，请检查 xcross-deploy 的 pymobiledevice3 11.84.0 环境。", file=sys.stderr)
        return 1
    except Exception as exc:
        msg = (
            str(exc)
            if isinstance(exc, (ValueError, FileNotFoundError))
            else "检查输入文件、设备连接、开发者模式和目标应用状态。"
        )
        print(f"{type(exc).__name__} {msg}", file=sys.stderr)
        return 1
    finally:
        logging.disable(level)
