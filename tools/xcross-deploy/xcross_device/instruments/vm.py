"""Standalone snapshots. VM tracking can briefly pause a process."""

import asyncio
import csv
from datetime import datetime
import json
import re
from collections import defaultdict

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

# Selected VM_MEMORY_* constants in XNU osfmk/mach/vm_statistics.h.
TAGS = {
    1: "MALLOC",
    2: "MALLOC_SMALL",
    3: "MALLOC_LARGE",
    4: "MALLOC_HUGE",
    6: "REALLOC",
    7: "MALLOC_TINY",
    8: "MALLOC_LARGE_REUSABLE",
    9: "MALLOC_LARGE_REUSED",
    11: "MALLOC_NANO",
    12: "MALLOC_MEDIUM",
    13: "MALLOC_PROB_GUARD",
    20: "MACH_MSG",
    21: "IOKIT",
    30: "STACK",
    31: "GUARD",
    33: "DYLIB",
    35: "UNSHARED_PMAP",
    52: "CGIMAGE",
    60: "DYLD",
    61: "DYLD_MALLOC",
    88: "IOSURFACE",
    100: "IOACCELERATOR",
}
PAGES = {
    "residentBytes": "pages_resident",
    "dirtyBytes": "pages_dirtied",
    "swappedBytes": "pages_swapped_out",
}


def category(region):
    # Do not export mapped file paths, addresses, or arbitrary region annotations.
    segment = region.type or ""
    if not re.fullmatch(r"__[a-zA-Z0-9_]{1,32}", segment):
        segment = TAGS.get(region.user_tag, "VM")
    return f"{segment} [{region.user_tag}]"


def summarize(snapshot):
    regions = [r for r in snapshot.regions if not r.is_submap and r.size > 0]
    groups = defaultdict(lambda: dict(regions=0, mappedBytes=0, excluded=0))
    edges = []
    labels = []
    for i, r in enumerate(regions):
        labels.append(category(r))
        groups[labels[i]]["regions"] += 1
        edges.extend(((r.start, 1, i), (r.start + r.size, -1, i)))
    # Attribute each address interval once. Numeric VM tags and starts can repeat.
    active = set()
    excluded = set()
    prev = overlap = 0
    for pos, kind, i in sorted(edges):
        if len(active) == 1:
            groups[labels[next(iter(active))]]["mappedBytes"] += pos - prev
        elif len(active) > 1:
            overlap += pos - prev
        if kind < 0:
            active.remove(i)
        else:
            if active:
                excluded.add(i)
                if len(active) == 1:
                    excluded.add(next(iter(active)))
            active.add(i)
        prev = pos
    for i, r in enumerate(regions):
        group = groups[labels[i]]
        # There is no per-page bitmap for deduplicating partially overlapping regions.
        if i in excluded or not 0 < r.page_shift < 32:
            group["excluded"] += 1
            continue
        for key, attr in PAGES.items():
            group[key] = group.get(key, 0) + (getattr(r, attr) << r.page_shift)
    return {
        "deviceTotalBytes": snapshot.total_size,
        "mappedUnionBytes": sum(g["mappedBytes"] for g in groups.values()) + overlap,
        "overlapBytes": overlap,
        "excludedPageRegions": sum(g["excluded"] for g in groups.values()),
        "submaps": sum(1 for r in snapshot.regions if r.is_submap),
        "groups": dict(sorted(groups.items(), key=lambda item: -item[1].get("dirtyBytes", 0))),
    }


def save(data, out):
    out.mkdir(parents=True, exist_ok=False)
    (out / "vm.json").write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf8")
    samples = data["snapshots"]
    fields = ["regions", "mappedBytes", *PAGES, "excluded"]
    with (out / "vm.csv").open("x", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["category", *fields, *(["delta_" + k for k in fields] if len(samples) > 1 else [])])
        last = samples[-1]["groups"]
        first = samples[0]["groups"]
        for key in dict.fromkeys((*last, *first)):
            row = last.get(key, {})
            values = [row.get(k) for k in fields]
            if len(samples) > 1:
                before = first.get(key, {})
                for field in fields:
                    if field in PAGES and (row.get("excluded") or before.get("excluded")):
                        values.append(None)
                    else:
                        values.append(row.get(field, 0) - before.get(field, 0))
            writer.writerow([key, *values])


async def run(args):
    from pymobiledevice3.services.dvt.instruments.vm_tracking import VMTracking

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
    pid = None
    pid_info = None
    samples = []
    for i in range(2 if args.interval else 1):
        if i:
            await asyncio.sleep(args.interval)
        # A new service requests a full snapshot. Address-only deltas can
        # refer to multiple overlapping regions that share a start address.
        async with instruments_session(udid, wireless=wireless, remote_address=remote_addr) as (
            rsd,
            dvt,
            pc,
            _transport,
        ):
            if wireless and not version:
                version = rsd_device_meta(rsd)["ios"]
                if mode == "bundle":
                    cfg.update(await resolve_bundle_dvt(dvt, bid))
            if mode == "pid":
                current_info = await resolve_pid_info(dvt, int(cfg["pid"]))
                current = current_info["pid"]
                if pid_info is not None:
                    await verify_pid_unchanged(dvt, pid_info)
                else:
                    pid_info = current_info
                    cfg.setdefault("executable", pid_info["name"])
            else:
                current = await running(pc, bid, args)
            if pid is not None and current != pid:
                raise ValueError("快照前进程已变更")
            pid = current
            if not await pc.is_debuggable(pid):
                raise ValueError("VM 快照需要允许调试的开发应用")
            async with VMTracking(dvt) as service:
                stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
                sample = summarize(await service.snapshot(pid))
                if mode == "pid":
                    await verify_pid_unchanged(dvt, pid_info)
                elif await pc.process_identifier_for_bundle_identifier(bid) != pid:
                    raise ValueError("快照期间目标进程已变更")
                samples.append({"recorded": stamp, **sample})
    save(
        {
            "app": cfg.get("executable") or str(bid or f"pid-{pid}"),
            "build": cfg.get("build_number", ""),
            "ios": version,
            "pid": pid,
            "snapshots": samples,
        },
        args.out,
    )
    print("已采集", len(samples), "份 VM 快照。表中的驻留和脏页仅统计未重叠区域，不能当作物理内存占用。")
    print(json.dumps({k: v for k, v in samples[-1].items() if k != "groups"}))
