"""Windows iOS performance recording and offline Mach-O symbolication."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from datetime import datetime
import json
from pathlib import Path
import queue
import subprocess
import time
from typing import Any

from ..doctor import find_llvm_tool
from .target import (
    build_zero_config,
    device,
    image,
    instruments_session,
    parse_remote_address,
    resolve_bundle_dvt,
    resolve_bundle_usb,
    resolve_pid_info,
    rsd_device_meta,
    running,
    target_config,
    usb_device_meta,
    verify_pid_unchanged,
)
from . import cpu_counters, gpu_counters, kdebug_trace, metrics, pmi, power, scheduling, timeline

TIMER_FILTERS = {0x07FF0000, 0x1FFF0000}
TRACE_LIMIT = 96 * 1024**2


class StreamBuffer(queue.Queue):
    """The tap feeds raw, machine-wide events. Never persist them."""

    size_bytes = 0
    scheduler: scheduling.Filter | None = None
    demux: kdebug_trace.KdbufDemux | None = None

    def put(self, item, *a, **kw):
        if isinstance(item, bytes):
            consumer = self.demux or self.scheduler
            if consumer:
                item = consumer.select(item)
                if not item:
                    return
            self.size_bytes += len(item)
            if self.size_bytes > TRACE_LIMIT:
                raise ValueError("临时事件缓存达到限制，请缩短录制或增加采样间隔")
        return super().put(item, *a, **kw)


def get_task(shot, pid, uuid):
    tasks = shot["task_snapshots"]
    task = tasks.get(pid) or tasks.get(str(pid))
    if not task:
        raise ValueError("快照中没有目标 PID，请确认应用仍在前台运行")
    if uuid is None:
        return task, 0
    matches = [m for m in task.get("dyld_load_info", []) if str(m["imageUUID"]).upper() == uuid]
    if len(matches) != 1:
        raise ValueError("目标进程未加载配置中的 UUID，拒绝套用其他构建的符号")
    return task, int(matches[0]["imageLoadAddress"])


def ranges_for(task, cache, cfg, base):
    """Only known images, using UUIDs for the app and build-matched DeviceSupport for shared libraries."""
    ranges = [(base, base + cfg["span"], cfg["base"], cfg["dwarf"])]
    loaded = {str(m["imageUUID"]).upper(): int(m["imageLoadAddress"]) for m in task.get("dyld_load_info", [])}
    if "frameworks" in cfg:
        for folder in cfg["frameworks"].glob("*.framework"):
            path = folder / folder.stem
            if path.is_file():
                try:
                    uuid, vmaddr, size = image(path)
                except (ValueError, OSError):
                    continue
                if uuid in loaded:
                    addr = loaded[uuid]
                    ranges.append((addr, addr + size, vmaddr, path))
    support = cfg.get("device_support")
    if support and support.name == cfg.get("osbuild") and cache and cache.get("imageLoadAddress") is not None:
        root = support / "Symbols"
        paths = list((root / "usr/lib/system").glob("*.dylib"))
        paths.extend(
            root / "usr/lib" / f"{lib}.dylib"
            for lib in (
                "libobjc.A",
                "libc++.1",
                "libc++abi",
                "libdispatch",
                "libz.1",
                "libcompression",
                "libicucore.A",
                "libSystem.B",
                "libMobileGestalt",
                "libsqlite3",
            )
        )
        for group, names in (
            (
                "Frameworks",
                "Metal Foundation CoreFoundation QuartzCore Accelerate AVFoundation CoreAudio AudioToolbox MetalKit IOSurface Security CoreGraphics CoreText CFNetwork UIKit IOKit",
            ),
            (
                "PrivateFrameworks",
                "UIKitCore AudioToolboxCore GraphicsServices MetalTools MetalPerformanceShadersGraph IOAccelerator CoreServicesInternal AppleMetalGLRenderer",
            ),
        ):
            paths.extend(
                root / "System/Library" / group / (name + ".framework") / name for name in names.split()
            )
        for folder in (root / "System/Library/Extensions").glob("AGXMetal*.bundle"):
            paths.append(folder / folder.stem)
        slide = int(cache["imageLoadAddress"])
        for path in paths:
            if path.is_file():
                try:
                    _, vmaddr, size = image(path)
                except (OSError, ValueError):
                    continue
                if vmaddr:
                    ranges.append((vmaddr + slide, vmaddr + slide + size, vmaddr, path))
    ranges.sort(key=lambda r: r[0])
    return ranges


def user_pcs(event, pid):
    """Validate each kperf event independently, including the emitting thread."""
    info = event.th_info
    if not event.cs_frames or info is None or info.pid != pid or info.tid != event.ktraces[0].tid:
        return ()
    flags = {f.name for f in event.cs_flags or []}
    if not {"CALLSTACK_VALID", "CALLSTACK_64BIT"} <= flags or "CALLSTACK_KERNEL" in flags:
        return ()
    if not any(s.name == "KPERF_TI_RUNNING" for s in info.runmode):
        return ()
    # XNU osfmk/kperf/callstack.c kperf_ucallstack_sample/callstack_fixup_user
    # appends the saved LR to the synchronous frames, even if it is zero.
    # It is fixup data, not a parent of thread_start. Do not invent an edge.
    return event.cs_frames[:-1]


def parse_samples(stream, clock, task, cache, cfg, pid, base, start, duration):
    from bisect import bisect_right
    from pykdebugparser.pykdebugparser import PyKdebugParser
    from pykdebugparser.trace_handlers.perf import PerfEvent

    ranges = ranges_for(task, cache, cfg, base)
    starts = [r[0] for r in ranges]
    p: Any = PyKdebugParser()
    for key in ("numer", "denom", "mach_absolute_time", "usecs_since_epoch", "timezone"):
        setattr(p, key, clock[key])
    scale = clock["numer"] / clock["denom"] / 1e6
    labels = {
        int(k): str(v.get("pth_name") or v.get("dispatch_queue_label") or "")
        for k, v in task.get("thread_snapshots", {}).items()
    }
    result = []
    for event in p.traces(stream):
        if not isinstance(event, PerfEvent):
            continue
        pcs = user_pcs(event, pid)
        if not pcs:
            continue
        ts = (event.ktraces[0].timestamp - start) * scale
        if not 0 <= ts <= duration * 1000:
            continue
        frames = []
        for j, address in enumerate(pcs):
            if not address:
                continue
            # On arm64, a saved return address points past the calling instruction.
            pc = address - (4 if j else 0)
            idx = bisect_right(starts, pc) - 1
            if idx >= 0 and pc < ranges[idx][1]:
                lo, _, addr, path = ranges[idx]
                frames.append((path, pc - lo + addr))
            elif not frames or frames[-1] is not None:
                frames.append(None)
        if frames:
            result.append((round(ts, 3), event.ktraces[0].tid, frames[::-1]))
    result.sort(key=lambda r: r[0])
    return result, {str(t): labels.get(t, "") for t in {s[1] for s in result}}


def thread_snapshot(task):
    from pymobiledevice3.services.dvt.instruments.stackshot import THREAD_STATES, THREAD_QOS

    rows = []
    for tid, item in task.get("thread_snapshots", {}).items():
        fields = item.get("thread_snapshot", {})
        state = fields.get("ths_state", 0)
        rows.append(
            {
                "tid": int(tid),
                "name": item.get("pth_name") or item.get("dispatch_queue_label") or "",
                "states": [text for bit, text in THREAD_STATES.items() if state & bit],
                "qos": THREAD_QOS.get(fields.get("ths_eqos")),
                "priority": fields.get("ths_sched_priority"),
            }
        )
    return rows


async def record(cfg, args):
    from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import CoreProfileSessionTap
    from pymobiledevice3.services.dvt.instruments.graphics import Graphics
    from pymobiledevice3.services.dvt.instruments.sysmontap import Sysmontap

    mode = str(cfg.get("mode") or "config")
    is_system = mode == "system"
    remote_addr = cfg.get("remote_address")
    wireless = bool(cfg.get("wireless") or remote_addr is not None)

    want_power = bool(getattr(args, "power_profiler", False))
    want_thermal = bool(getattr(args, "thermal", False))
    want_hitches = bool(getattr(args, "hitches", False))
    want_metal_trace = bool(getattr(args, "metal_trace", False))
    want_frame_pacing = bool(getattr(args, "frame_pacing", False))
    want_raw_ktrace = bool(getattr(args, "raw_ktrace", False))
    want_gpu_counters = bool(getattr(args, "gpu_counters", False))
    gpu_profile = str(getattr(args, "gpu_profile", "auto") or "auto")
    aps_config_path = getattr(args, "aps_config", None)
    aps_config = gpu_counters.load_aps_config(aps_config_path) if aps_config_path else None
    pmi_threshold = getattr(args, "cpu_pmi", None)
    pmi_event = getattr(args, "pmc_event", pmi.DEFAULT_PMI_EVENT)
    recount_mode = getattr(args, "recount_mode", None)
    cpu_counter_mode = getattr(args, "cpu_counter_mode", None) or recount_mode
    pmc_events_arg = getattr(args, "pmc_events", None)
    want_cpu_counters = bool(getattr(args, "cpu_counters", False) or pmc_events_arg or getattr(args, "cpu_counter_mode", None))
    want_syscalls = bool(getattr(args, "syscalls", False))
    want_vm_faults = bool(getattr(args, "vm_faults", False))
    want_hangs = bool(getattr(args, "hangs", False))
    want_http_trace = bool(getattr(args, "http_trace", False))
    want_ane = bool(getattr(args, "ane", False))
    want_gcd = bool(getattr(args, "gcd", False))
    want_dyld = bool(getattr(args, "dyld", False))
    want_runtime = bool(want_ane or want_gcd or want_dyld)
    template_name = getattr(args, "template", None)
    use_pmi = bool(pmi_threshold is not None and not args.counters_only and not is_system)

    udid: str | None = cfg.get("udid")
    osversion = ""
    osbuild = str(cfg.get("osbuild") or "")
    product_type = ""
    metal = None

    if not wireless:
        if mode == "config":
            udid, osversion, metal = await device(cfg)
            osbuild = str(cfg.get("osbuild") or "")
        else:
            meta = await usb_device_meta(udid)
            udid = meta["udid"]
            osversion = meta["ios"]
            osbuild = meta["osbuild"]
            product_type = meta["productType"]
            cfg["osbuild"] = osbuild
            if mode == "bundle":
                bmeta = await resolve_bundle_usb(udid, cfg["installed_bundle_id"])
                cfg.update(bmeta)
                metal = bmeta["metalFlag"]

    bid = cfg.get("installed_bundle_id")
    data: dict[str, Any] = {
        "ios": osversion,
        "osbuild": osbuild,
        "scope": "system" if is_system else "process",
        "transport": "wireless-rsd" if wireless else "usb-rsd",
        "stackFormat": "arm64-kperf-running-v1",
        "samplingMode": (
            "system"
            if is_system
            else ("pmi" if use_pmi else ("counters-only" if args.counters_only else "timer"))
        ),
        "app": cfg.get("executable") or (f"{product_type or 'iPhone'} (System)" if is_system else ""),
        "build": cfg.get("build_number") or (osbuild if is_system else ""),
        "pid": 0 if is_system else None,
        "metalFlag": metal,
        "duration": args.seconds,
        "interval": None if (is_system or args.counters_only or use_pmi) else args.sample_ms,
        "cpu": [],
        "graphics": [],
        "warnings": [],
    }
    if template_name:
        data["template"] = str(template_name)
    raw = StreamBuffer()
    sched_tracker: scheduling.Schedule | None = None
    thermal_tracker: kdebug_trace.ThermalTracker | None = None
    hitch_tracker: kdebug_trace.HitchTracker | None = None
    metal_tracker: kdebug_trace.MetalTraceTracker | None = None
    pmc_tracker: cpu_counters.PmcCounterTracker | None = None
    syscall_tracker: kdebug_trace.SyscallTracker | None = None
    vm_fault_tracker: kdebug_trace.VmFaultTracker | None = None
    hang_tracker: kdebug_trace.HangTracker | None = None
    runtime_tracker: kdebug_trace.RuntimeTraceTracker | None = None
    signpost_collector: power.SignpostCollector | None = None

    want_schedule = bool(args.schedule and not is_system)
    want_kdebug_trackers = bool(
        want_schedule
        or want_thermal
        or want_hitches
        or want_metal_trace
        or want_cpu_counters
        or want_syscalls
        or want_vm_faults
        or want_hangs
        or want_runtime
    )
    need_tap = bool(want_kdebug_trackers or (not args.counters_only and not is_system))

    async with instruments_session(udid, wireless=wireless, remote_address=remote_addr) as (
        rsd,
        dvt,
        pc,
        transport,
    ):
        data["transport"] = transport
        if wireless:
            rmeta = rsd_device_meta(rsd)
            osversion = rmeta["ios"]
            osbuild = rmeta["osbuild"]
            product_type = rmeta["productType"]
            cfg["osbuild"] = osbuild
            data["ios"] = osversion
            data["osbuild"] = osbuild
            if not udid and rmeta["udid"]:
                udid = rmeta["udid"]
            if mode == "bundle":
                bmeta = await resolve_bundle_dvt(dvt, bid)
                cfg.update(bmeta)
                metal = bmeta["metalFlag"]
                data["metalFlag"] = metal

        pid_info: dict[str, Any] | None = None
        if is_system:
            pid = 0
            data["app"] = f"{product_type or 'iPhone'} (System)"
            data["build"] = osbuild
        elif mode == "pid":
            pid_info = await resolve_pid_info(dvt, int(cfg["pid"]))
            pid = pid_info["pid"]
            data["app"] = pid_info["name"]
            cfg.setdefault("executable", pid_info["name"])
            data["build"] = ""
        else:
            pid = await running(pc, bid, args)
            data["app"] = cfg.get("executable") or str(bid)
            data["build"] = cfg.get("build_number", "")
        data["pid"] = pid

        tap = None
        cache = {}
        stream = None
        task = None
        base = 0
        clock: dict[str, Any] = {}
        start = 0
        ktrace_filters: set[int] = set()
        selected_pmc_events: list[str] = []
        kpep_norm: dict[str, Any] | None = None
        recount_spec: dict[str, Any] | None = None

        async with contextlib.AsyncExitStack() as ctx:
            before = time.perf_counter()
            clock = await CoreProfileSessionTap.get_time_config(dvt)
            anchor = (before + time.perf_counter()) / 2
            ms_per_tick = float(clock["numer"]) / clock["denom"] / 1e6
            mon = None
            columns: list[str] = []
            if not is_system:
                mon = await ctx.enter_async_context(await Sysmontap.create(dvt, 500))
                columns = [x.name for x in dataclasses.fields(mon.process_attributes_cls)]
            gpu = None
            try:
                gpu = await ctx.enter_async_context(Graphics(dvt))
            except Exception as exc:
                data["warnings"].append(f"设备 Graphics 通道不可用，已自动跳过（{type(exc).__name__}）。")

            if need_tap:
                filters: set[int] = set(TIMER_FILTERS) if (not args.counters_only and not is_system) else set()
                if use_pmi or want_cpu_counters:
                    filters.add(kdebug_trace.PMI_PERF_FILTER)
                if want_schedule:
                    filters.add(scheduling.MACH_SCHED)
                if want_thermal:
                    filters.add(kdebug_trace.THERMAL_FILTER)
                if want_hitches:
                    filters.update(kdebug_trace.CA_FILTERS)
                if want_metal_trace:
                    filters.add(kdebug_trace.METAL_FILTER)
                    filters.add(0x31CA0000)
                if want_syscalls:
                    filters.update(kdebug_trace.SYSCALL_FILTERS)
                if want_vm_faults:
                    filters.add(kdebug_trace.VM_FAULT_FILTER)
                if want_hangs:
                    filters.add(kdebug_trace.HANG_FILTER)
                if want_ane:
                    filters.update(kdebug_trace.ANE_FILTERS)
                if want_gcd:
                    filters.add(kdebug_trace.GCD_FILTER)
                if want_dyld:
                    filters.update(kdebug_trace.DYLD_FILTERS)
                ktrace_filters = set(filters)

                if use_pmi or want_cpu_counters:
                    try:
                        kpep_norm, modes_raw = await pmi.query_raw_pmu_databases(dvt)
                    except Exception:
                        kpep_norm, modes_raw = None, []
                    if use_pmi and kpep_norm and pmi_event == pmi.DEFAULT_PMI_EVENT:
                        pmi_event = cpu_counters.resolve_default_cycle_event(kpep_norm)
                    if want_cpu_counters:
                        max_slots = 8
                        if kpep_norm:
                            total_hw = int(kpep_norm.get("fixedCount", 0)) + int(kpep_norm.get("configCount", 0))
                            if total_hw > 0:
                                max_slots = min(8, total_hw)
                        if pmc_events_arg:
                            raw_list = [e.strip() for e in str(pmc_events_arg).split(",") if e.strip()]
                            resolved_list: list[str] = []
                            for ev in raw_list:
                                r = cpu_counters.resolve_event_name(kpep_norm, ev) if kpep_norm else ev
                                if r is None:
                                    data["warnings"].append(f"当前设备的 kpepDatabase 未找到 PMU 事件 '{ev}'，尝试按原名下发。")
                                    r = ev
                                if r not in resolved_list:
                                    resolved_list.append(r)
                            if len(resolved_list) > max_slots:
                                data["warnings"].append(
                                    f"请求了 {len(resolved_list)} 个 PMU 事件，超过当前设备上限 {max_slots}，已截断为前 {max_slots} 个。"
                                )
                                resolved_list = resolved_list[:max_slots]
                            selected_pmc_events = resolved_list
                        elif cpu_counter_mode:
                            recount_spec = cpu_counters.select_recount_mode(
                                modes_raw, str(cpu_counter_mode), kpep=kpep_norm
                            )
                            if recount_spec and recount_spec.get("requiredEvents"):
                                selected_pmc_events = list(recount_spec["requiredEvents"])[:max_slots]
                            else:
                                data["warnings"].append(
                                    f"当前设备的 allAnalysisModes 未匹配到 Recount 模式 '{cpu_counter_mode}'，回退为默认通用硬件 PMU 事件。"
                                )
                                selected_pmc_events = cpu_counters.resolve_default_pmc_events(kpep_norm, max_events=max_slots)
                        else:
                            selected_pmc_events = cpu_counters.resolve_default_pmc_events(kpep_norm, max_events=max_slots)

                tap_obj = CoreProfileSessionTap(
                    dvt,
                    clock,
                    filters,
                    sample_callstacks=False,
                    sample_interval=(
                        None if (is_system or args.counters_only or use_pmi or want_cpu_counters) else args.sample_ms * 1_000_000
                    ),
                )
                if use_pmi:
                    trigger = pmi.apply_pmi_trigger(
                        tap_obj,
                        event_mnemonic=pmi_event,
                        threshold=int(pmi_threshold),
                        recount_mode=recount_mode,
                        pmc_events=selected_pmc_events if want_cpu_counters else None,
                        callstacks=True,
                    )
                    pmi_info: dict[str, Any] = {
                        "event": trigger["pmiem"],
                        "threshold": trigger["pmiet"],
                        "recountMode": recount_mode,
                    }
                    if selected_pmc_events:
                        pmi_info["pmcEvents"] = list(selected_pmc_events)
                    try:
                        catalog = await pmi.query_pmu_catalog(dvt)
                        pmi_info["silicon"] = catalog.get("silicon")
                        pmi_info["kpep"] = catalog.get("kpep")
                    except Exception:
                        pass
                    data["pmi"] = pmi_info
                elif want_cpu_counters and selected_pmc_events:
                    pmi.apply_pmc_trigger(
                        tap_obj,
                        selected_pmc_events,
                        interval_ns=args.sample_ms * 1_000_000,
                        callstacks=(not args.counters_only and not is_system),
                        recount_mode=cpu_counter_mode if recount_spec else None,
                    )
                tap = await ctx.enter_async_context(tap_obj)
                if not is_system:
                    shot = await tap.get_stackshot(timeout=12)
                    task, base = get_task(shot, pid, cfg.get("uuid"))
                    cache = (
                        task.get("shared_cache_dyld_load_info") or shot.get("shared_cache_dyld_load_info") or {}
                    )
                    data["osbuild"] = cfg["osbuild"]
                    data["threadsAtStart"] = thread_snapshot(task)
                    if not args.counters_only:
                        data["uuid"] = cfg["uuid"]
                        stream = tap.get_kdbuf_stream(raw)
            origin = time.perf_counter()
            start = clock["mach_absolute_time"] + round((origin - anchor) * 1000 / ms_per_tick)
            epoch_start = clock["usecs_since_epoch"] / 1e6 + (origin - anchor)

            target_tids = (
                {r["tid"] for r in data.get("threadsAtStart", [])}
                if (not is_system and data.get("threadsAtStart"))
                else None
            )
            if want_schedule:
                threads = {r["tid"]: r["name"] for r in data["threadsAtStart"]}
                data["threadNames"] = {str(k): v for k, v in threads.items()}
                sched_tracker = scheduling.Schedule(threads, start, ms_per_tick * 1000, args.seconds)
            if want_thermal:
                thermal_tracker = kdebug_trace.ThermalTracker(start, ms_per_tick, args.seconds)
            if want_hitches:
                hitch_tracker = kdebug_trace.HitchTracker(start, ms_per_tick, args.seconds)
            if want_metal_trace:
                metal_tracker = kdebug_trace.MetalTraceTracker(start, ms_per_tick, args.seconds)
            if want_cpu_counters and selected_pmc_events:
                pmc_tracker = cpu_counters.PmcCounterTracker(
                    selected_pmc_events,
                    start,
                    ms_per_tick,
                    args.seconds,
                    kpep=kpep_norm,
                    recount_spec=recount_spec,
                )
            if want_syscalls:
                syscall_tracker = kdebug_trace.SyscallTracker(start, ms_per_tick, args.seconds, target_tids=target_tids)
            if want_vm_faults:
                vm_fault_tracker = kdebug_trace.VmFaultTracker(start, ms_per_tick, args.seconds, target_tids=target_tids)
            if want_hangs:
                hang_tracker = kdebug_trace.HangTracker(start, ms_per_tick, args.seconds, target_tids=target_tids)
            if want_runtime:
                runtime_tracker = kdebug_trace.RuntimeTraceTracker(
                    start,
                    ms_per_tick,
                    args.seconds,
                    enable_ane=want_ane,
                    enable_gcd=want_gcd,
                    enable_dyld=want_dyld,
                    target_tids=target_tids,
                )
            if want_kdebug_trackers:
                raw.demux = kdebug_trace.KdbufDemux(
                    stacks=not args.counters_only and not is_system,
                    schedule=sched_tracker,
                    thermal=thermal_tracker,
                    hitches=hitch_tracker,
                    metal=metal_tracker,
                    pmc=pmc_tracker,
                    syscalls=syscall_tracker,
                    vm_faults=vm_fault_tracker,
                    hangs=hang_tracker,
                    runtime=runtime_tracker,
                )

            data["recorded"] = datetime.now().astimezone().isoformat(timespec="seconds")
            if is_system:
                print(
                    f"整机录制 {data['app']}（{transport}），iOS {osversion}，{args.seconds} 秒。",
                    flush=True,
                )
            else:
                print(
                    f"录制 {data['app']}，PID {pid}（{transport}），iOS {osversion}，{args.seconds} 秒。",
                    flush=True,
                )
            extra: dict[str, Any] = {}
            if not is_system and args.gauges:
                extra.update(
                    network=metrics.network(dvt, data, epoch_start), energy=metrics.energy(dvt, data, origin)
                )
            if not is_system and args.metal_hud:
                extra["hud"] = metrics.hud(udid, data, origin)
            for name in extra:
                data[name] = []

            bg_jobs: list[asyncio.Task[Any]] = [
                asyncio.create_task(metrics.optional(data, key, coro)) for key, coro in extra.items()
            ]
            if want_power or want_frame_pacing or want_http_trace:
                signpost_collector = power.SignpostCollector(
                    duration=args.seconds,
                    start_ticks=start,
                    ms_per_tick=ms_per_tick,
                    epoch_start=epoch_start,
                    target_pid=None if is_system else pid,
                    enable_power=want_power,
                    enable_frame_pacing=want_frame_pacing,
                    enable_http=want_http_trace,
                )
                bg_jobs.append(
                    asyncio.create_task(
                        metrics.optional(
                            data,
                            "signposts",
                            power.collect(
                                dvt,
                                signpost_collector,
                                origin,
                                clock,
                                power=want_power,
                                frame_pacing=want_frame_pacing,
                                http_trace=want_http_trace,
                            ),
                        )
                    )
                )
            if want_gpu_counters:
                async def run_gpu_counters():
                    try:
                        await gpu_counters.collect(
                            dvt,
                            data,
                            start,
                            ms_per_tick,
                            tracing_pid=-1 if is_system else pid,
                            profile_mode=gpu_profile,
                            aps_config=aps_config,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        data["warnings"].append(f"gpuCounters 采集中断（{type(exc).__name__}）。")

                bg_jobs.append(asyncio.create_task(run_gpu_counters()))

            async def sample_process():
                prev = None
                async for batch in mon:
                    if not isinstance(batch, dict) or "Processes" not in batch:
                        continue
                    t = (batch["EndMachAbsTime"] - start) * ms_per_tick
                    if t < 0 or t > args.seconds * 1000 or (prev is not None and t <= prev[0]):
                        continue
                    entry = batch["Processes"].get(pid)
                    if entry is None:
                        continue
                    row = dict(zip(columns, entry, strict=True))
                    if row.get("pid") != pid:
                        continue
                    values = metrics.cpu_row(row)
                    if values["cpu"] is not None:
                        data["cpu"].append(
                            {"ms": round(t, 3), **values, **metrics.rates(metrics.RATES, t, row, prev)}
                        )
                    prev = t, row

            async def sample_graphics():
                first = True
                async for sample in gpu:
                    if not isinstance(sample, dict):
                        continue
                    if first:
                        first = False
                        continue
                    t = (time.perf_counter() - origin) * 1e3
                    if 0 <= t <= args.seconds * 1000:
                        data["graphics"].append({"ms": round(t, 3), **metrics.gpu_row(sample)})

            jobs: list[asyncio.Task[Any]] = []
            if not is_system and mon is not None:
                jobs.append(asyncio.create_task(sample_process()))
            if gpu is not None:
                jobs.append(asyncio.create_task(sample_graphics()))
            if tap:
                jobs.append(asyncio.create_task(tap.pump_kdbuf_chunks(raw)))
            try:
                if jobs:
                    finished, _ = await asyncio.wait(
                        jobs, timeout=args.seconds + 0.35, return_when=asyncio.FIRST_COMPLETED
                    )
                    for job in finished:
                        job.result()
                    if finished:
                        raise ValueError("设备提前结束了录制")
                else:
                    await asyncio.sleep(args.seconds + 0.35)
            finally:
                for job in jobs + bg_jobs:
                    job.cancel()
                await asyncio.gather(*jobs, *bg_jobs, return_exceptions=True)

        if want_raw_ktrace:
            # Allow kperf lock from the primary tap to settle before opening curkt=True snapshot.
            await asyncio.sleep(0.35)
            try:
                data["ktraceInfo"] = await kdebug_trace.collect_raw_ktrace(
                    dvt,
                    filters=ktrace_filters or {kdebug_trace.THERMAL_FILTER, 0x31CA0000},
                    duration=0.8,
                )
            except Exception as exc:
                data["warnings"].append(f"raw .ktrace v3 采集失败（{type(exc).__name__}）。")

        if mode in ("config", "bundle"):
            if await pc.process_identifier_for_bundle_identifier(bid) != pid:
                raise ValueError("录制时目标进程退出或重启，已丢弃采样")
        elif mode == "pid" and pid_info is not None:
            await verify_pid_unchanged(dvt, pid_info)

    if signpost_collector:
        signpost_collector.finish(data)
    if sched_tracker:
        sched_tracker.finish(data)
    if thermal_tracker:
        thermal_tracker.finish(
            data, extra_events=signpost_collector.thermal_from_power if signpost_collector else None
        )
    elif signpost_collector and signpost_collector.thermal_from_power:
        data["thermal"] = signpost_collector.thermal_from_power
    if hitch_tracker:
        hitch_tracker.finish(data)
    if metal_tracker:
        metal_tracker.finish(data)
    if pmc_tracker:
        pmc_tracker.finish(data)
    if syscall_tracker:
        syscall_tracker.finish(data)
    if vm_fault_tracker:
        vm_fault_tracker.finish(data)
    if hang_tracker:
        hang_tracker.finish(data)
    if runtime_tracker:
        runtime_tracker.finish(data)

    if is_system:
        has_any_signal = bool(
            data["graphics"]
            or data.get("powerMetrics")
            or data.get("thermal")
            or (data.get("hitches") or {}).get("vsyncCount")
            or (data.get("metalTrace") or {}).get("totalEvents")
            or data.get("gpuInfo")
            or data.get("ktraceInfo")
            or (data.get("cpuCounters") or {}).get("kpcEventsSeen")
            or (data.get("syscalls") or {}).get("totalCount")
            or (data.get("vmFaults") or {}).get("totalCount")
            or (data.get("hangs") or {}).get("runloopIterations")
            or data.get("httpTransactions")
            or (data.get("runtimeTrace") or {}).get("domains")
        )
        if not has_any_signal:
            raise ValueError("整机录制未收到任何设备指标，请确认设备连接与开发者模式")
    else:
        if not data["cpu"]:
            raise ValueError("本次没有目标 PID 的样本，请确认屏幕已解锁且应用在前台")
        if len(data["cpu"]) < args.seconds:
            data["warnings"].append("进程指标存在缺口。")
    if len(data["graphics"]) < max(1, args.seconds // 2):
        data["warnings"].append("设备图形指标存在缺口。")
    for section in extra:
        if not data[section]:
            msg = (
                "未收到目标进程的 Metal HUD 数据。需在冷启动时启用 HUD 日志。"
                if section == "hud"
                else f"{section} 未收到有效样本。"
            )
            data["warnings"].append(msg)

    if tap and task and not args.counters_only and not is_system:
        print("设备录制已结束，正在本地匹配主程序调用栈。", flush=True)
        stacks, names = parse_samples(stream, clock, task, cache, cfg, pid, base, start, args.seconds)
        if not stacks:
            raise ValueError("没有采到目标进程的栈。检查前台状态，或使用 --counters-only。")
        data.setdefault("threadNames", {}).update(names)
        return data, stacks
    return data, []


def symbolize(cfg, exe, stacks):
    unique = sorted({key for _, _, path in stacks for key in path if key is not None})
    if not unique:
        return {}
    cmd = [str(exe), "--no-inlines", "--demangle", "--output-style=JSON"]
    request = "".join(f'CODE "{file.as_posix()}" {pc:#x}\n' for file, pc in unique)
    result = subprocess.run(
        cmd,
        input=request,
        text=True,
        encoding="utf8",
        errors="replace",
        capture_output=True,
        timeout=180,
        check=True,
    )
    mappings = sorted(cfg["source_map"].items(), key=lambda kv: len(kv[0]), reverse=True)
    out = {}
    for (file, pc), line in zip(unique, result.stdout.splitlines(), strict=True):
        response = json.loads(line)
        if int(response["Address"], 16) != pc or Path(response["ModuleName"]) != file:
            raise ValueError("符号输出与采样地址不一致")
        top = (response.get("Symbol") or [{}])[0]
        name = top.get("FunctionName", "")
        src = top.get("FileName", "").replace("\\", "/")
        for remote, local in mappings:
            remote = remote.replace("\\", "/").rstrip("/")
            if src.startswith(remote + "/"):
                src = local.as_posix() + src[len(remote) :]
                break
        if src.startswith("/"):
            src = Path(src).name
        resolved = bool(name and name != "??")
        client = file == cfg["dwarf"]
        if not resolved:
            name = cfg["executable"] + "+" + hex(pc - cfg["base"]) if client else "[" + file.name + "]"
        out[(file, pc)] = {
            "name": name,
            "module": file.name,
            "client": client,
            "resolved": resolved,
            "file": src,
            "line": int(top.get("Line") or 0),
        }
    return out


def prepare(data, stack_rows, symbols):
    frames = []
    numbers = {}
    samples = []
    for timestamp, tid, path in stack_rows:
        indices = []
        for value in path:
            frame = (
                symbols[value]
                if value is not None
                else {
                    "name": "[unmapped]",
                    "module": "Unknown",
                    "client": False,
                    "resolved": False,
                    "file": "",
                    "line": 0,
                }
            )
            key = (frame["name"], frame["file"], frame["line"], frame["module"])
            if key not in numbers:
                numbers[key] = len(frames)
                frames.append(frame)
            indices.append(numbers[key])
        samples.append([timestamp, tid, indices])
    data["frames"] = frames
    data["samples"] = samples
    client = [v for v in symbols.values() if v["client"]]
    data["symbols"] = {
        "unique": len(client),
        "resolved": sum(bool(r["resolved"]) for r in client),
        "otherResolved": sum(r["resolved"] and not r["client"] for r in symbols.values()),
        "lines": sum(bool(r["line"] and r["file"]) for r in client),
        "clientSamples": sum(any(frames[v]["client"] for v in stack) for _, _, stack in samples),
    }
    if samples and not data["symbols"]["resolved"]:
        raise ValueError("未解析出任何主程序函数，无法确认符号结果")
    return data


def run(args):
    stacks = not args.counters_only and not getattr(args, "system", False)
    if args.config is not None:
        cfg = target_config(args.config, stacks=stacks)
        if getattr(args, "udid", None):
            cfg["udid"] = args.udid
        remote_addr = parse_remote_address(getattr(args, "remote_address", None))
        cfg["wireless"] = bool(getattr(args, "wireless", False) or remote_addr is not None)
        cfg["remote_address"] = remote_addr
    else:
        cfg = build_zero_config(args, stacks=stacks)

    symbolizer = args.symbolizer
    if stacks:
        if not symbolizer:
            symbolizer = (
                cfg["llvm_bin"] / "llvm-symbolizer.exe"
                if cfg.get("llvm_bin")
                else find_llvm_tool("llvm-symbolizer.exe")
            )
        if not symbolizer or not symbolizer.is_file():
            raise ValueError("找不到 llvm-symbolizer.exe，请设置 --symbolizer、llvm_bin 或 XCROSS_LLVM_BIN")

    async def at_most():
        return await asyncio.wait_for(record(cfg, args), timeout=args.seconds + 60)

    data, stack_rows = asyncio.run(at_most())
    symbols = symbolize(cfg, symbolizer, stack_rows)
    prepare(data, stack_rows, symbols)
    timeline.save(data, args.out)
    summary: dict[str, Any] = {
        "scope": data.get("scope", "process"),
        "transport": data.get("transport", "usb-rsd"),
        **{k: len(data[k]) for k in ("cpu", "graphics", "network", "energy") if k in data},
        "hudFrames": sum(len(b["intervals"]) for b in data.get("hud", [])),
        "samples": len(data["samples"]),
        "scheduledRuns": len(data.get("schedule", [])),
        "symbols": data["symbols"],
        "warnings": data["warnings"],
    }
    if "powerMetrics" in data:
        summary["powerMetrics"] = len(data["powerMetrics"])
    if "thermal" in data:
        summary["thermalTransitions"] = len(data["thermal"])
    if "hitches" in data:
        summary["hitches"] = data["hitches"].get("hitchCount", 0)
        summary["vsyncs"] = data["hitches"].get("vsyncCount", 0)
    if "metalTrace" in data:
        summary["metalSpans"] = data["metalTrace"].get("spanCount", 0)
        summary["metalEvents"] = data["metalTrace"].get("totalEvents", 0)
    if "framePacing" in data:
        summary["framePacing"] = len(data["framePacing"])
    if "ktraceInfo" in data:
        summary["ktraceChunks"] = data["ktraceInfo"].get("chunkCount", 0)
    if "gpuCounters" in data:
        gc = data["gpuCounters"]
        summary["gpuCountersStatus"] = gc.get("status")
        summary["gpuProfileMode"] = gc.get("profileMode")
        summary["gpuCounterSamples"] = len(gc.get("samples") or [])
        aps_sum = gc.get("apsSummary")
        if isinstance(aps_sum, dict):
            summary["gpuApsChunks"] = aps_sum.get("chunks", 0)
            summary["gpuApsCounterPackets"] = aps_sum.get("totalCounterPackets", 0)
            if isinstance(aps_sum.get("gpuFreqMHz"), dict):
                summary["gpuFreqMHzAvg"] = aps_sum["gpuFreqMHz"].get("avg")
        derived = gc.get("derivedCounters")
        if isinstance(derived, dict):
            summary["gpuDerivedCounters"] = derived.get("derivedCount", 0)
            summary["gpuCategories"] = len(derived.get("byCategory") or {})
    if "cpuCounters" in data:
        cc = data["cpuCounters"]
        summary["cpuCountersStatus"] = cc.get("status")
        summary["cpuPmcEvents"] = len(cc.get("events") or [])
        summary["cpuKpcEvents"] = cc.get("kpcEventsSeen", 0)
        univ = cc.get("universalMetrics") or {}
        if "ipc" in univ:
            summary["cpuIpc"] = univ["ipc"]
        if isinstance(cc.get("recount"), dict):
            summary["cpuRecountMode"] = cc["recount"].get("mode")
            summary["cpuRecountMetrics"] = len(cc["recount"].get("metrics") or [])
    if "hangs" in data:
        summary["hangs"] = data["hangs"].get("totalHangCount", 0)
    if "syscalls" in data:
        summary["syscalls"] = data["syscalls"].get("totalCount", 0)
    if "vmFaults" in data:
        summary["vmFaults"] = data["vmFaults"].get("totalCount", 0)
    if "httpTransactions" in data:
        summary["httpTransactions"] = len(data["httpTransactions"])
    if "pmi" in data:
        summary["pmiEvent"] = data["pmi"].get("event")
        summary["pmiThreshold"] = data["pmi"].get("threshold")
    print(json.dumps(summary, ensure_ascii=False))
