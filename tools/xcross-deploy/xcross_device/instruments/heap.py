"""Explicit heap diagnostics, separated from time-sensitive recording."""

import asyncio
import dataclasses
from datetime import datetime
import json
import time

from .target import (
    build_zero_config,
    device,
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

MAX_EVENTS = 1_000_000


async def leak_count(service, pid):
    # The convenience memory_graph() asks for addresses and defaults an absent
    # count to zero. Request just the count and never persist a returned graph.
    from pymobiledevice3.dtx import PInt64

    response = await service.request_graph_options_(
        PInt64(pid), {"LeakedCount": True, "LeakedAddresses": False, "LeakedGraphOnly": True}
    )
    return checked_count(response)


def checked_count(response):
    count = (response or {}).get("LeakedCount")
    if type(count) is not int or count < 0:
        raise ValueError("设备没有返回有效的泄漏计数，不能当作零泄漏")
    return count


async def collect(allocations, stats, seconds):
    start = time.monotonic()
    n = 0
    timeout = asyncio.timeout(seconds)
    try:
        async with timeout:
            async for event in allocations:
                stats.add(event)
                n += 1
                if n >= MAX_EVENTS or time.monotonic() - start >= seconds:
                    break
            else:
                raise ValueError("分配事件流提前结束")
    except TimeoutError:
        if not timeout.expired():
            raise
    categories = [dataclasses.asdict(c) for c in stats.categories()]
    if not categories:
        raise ValueError("没有收到可统计的堆分配记录")
    return {
        "events": n,
        "truncated": n >= MAX_EVENTS,
        "sampleSeconds": round(time.monotonic() - start, 3),
        "categories": categories,
    }


async def launch_for_allocations(pc, bid, service):
    # Check again after preparing the environment in case the user opened the app.
    env = await service.launch_environment()
    if not env:
        raise ValueError("未获得分配跟踪环境，未启动应用")
    if (await pc.process_identifier_for_bundle_identifier(bid) or 0) > 0:
        raise ValueError("应用已运行，无法添加分配跟踪环境。已保留原进程")
    pid = await pc.launch(
        bundle_id=bid, arguments=[], kill_existing=False, start_suspended=False, environment=env
    )
    if (
        not pid
        or pid <= 0
        or await pc.process_identifier_for_bundle_identifier(bid) != pid
        or not await pc.is_debuggable(pid)
    ):
        raise ValueError("未确认到可调试的目标进程，未附加分配跟踪")
    await service.attach(pid)
    return pid


async def run(args):
    if args.config is not None:
        cfg = target_config(args.config, stacks=False)
        if getattr(args, "udid", None):
            cfg["udid"] = args.udid
        remote_addr = parse_remote_address(getattr(args, "remote_address", None))
        wireless = bool(getattr(args, "wireless", False) or remote_addr is not None)
    else:
        cfg = build_zero_config(args, stacks=False)
        remote_addr = cfg["remote_address"]
        wireless = cfg["wireless"]

    mode = cfg["mode"]
    udid = cfg.get("udid")
    version = ""
    if not wireless:
        if mode == "config":
            udid, version, _ = await device(cfg)
        else:
            meta = await usb_device_meta(udid)
            udid = meta["udid"]
            version = meta["ios"]
            if mode == "bundle":
                cfg.update(await resolve_bundle_usb(udid, cfg["installed_bundle_id"]))

    bid = cfg.get("installed_bundle_id")
    pid_info = None
    async with instruments_session(udid, wireless=wireless, remote_address=remote_addr) as (
        rsd,
        dvt,
        pc,
        _transport,
    ):
        if wireless:
            version = rsd_device_meta(rsd)["ios"]
            if mode == "bundle":
                cfg.update(await resolve_bundle_dvt(dvt, bid))
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        if args.command == "leaks":
            from pymobiledevice3.services.dvt.instruments.leaks import Leaks

            if mode == "pid":
                pid_info = await resolve_pid_info(dvt, int(cfg["pid"]))
                pid = pid_info["pid"]
                cfg.setdefault("executable", pid_info["name"])
            else:
                pid = await running(pc, bid, args)
            if not await pc.is_debuggable(pid):
                raise ValueError("泄漏扫描需要允许调试的开发应用")
            print(f"正在扫描 PID {pid}，堆扫描可能暂停应用。", flush=True)
            async with Leaks(dvt) as tracker:
                start = time.monotonic()
                count = await leak_count(tracker.service, pid)
                result = {"leakedAllocations": count, "scanSeconds": round(time.monotonic() - start, 3)}
        else:
            from pymobiledevice3.services.dvt.instruments.allocations import Allocations, AllocationStatistics

            if (await pc.process_identifier_for_bundle_identifier(bid) or 0) > 0:
                raise ValueError("应用已运行，未启动或替换进程。分配跟踪需要显式冷启动")
            async with Allocations(dvt) as tracker:
                pid = await launch_for_allocations(pc, bid, tracker)
                result = await collect(tracker, AllocationStatistics(), args.seconds)
        if mode == "pid":
            await verify_pid_unchanged(dvt, pid_info)
        elif await pc.process_identifier_for_bundle_identifier(bid) != pid:
            raise ValueError("堆诊断期间目标进程已变化，已放弃本次结果")
    data = {
        "app": cfg.get("executable") or str(bid or f"pid-{pid}"),
        "build": cfg.get("build_number", ""),
        "pid": pid,
        "ios": version,
        "recorded": stamp,
        **result,
    }
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / (args.command + ".json")).write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf8"
    )
    if args.command == "leaks":
        print(f"设备报告 {result['leakedAllocations']} 个疑似泄漏分配。此数不等于独立缺陷数。")
    else:
        print("已处理", result["events"], "条事件。存活分配不等于泄漏。")
        if result["truncated"]:
            print("已达事件上限，结果只包含前段样本。")
