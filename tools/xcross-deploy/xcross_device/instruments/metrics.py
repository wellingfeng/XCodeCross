"""Process-level counters. Never store device-wide process tables or arbitrary log lines."""

import asyncio
import math
import re
import time
from datetime import datetime

from ..session import lockdown_context

MIB = 1024**2
# Sysmontap totals are cumulative. An interval is only valid between observations
# of the same process, with a monotonic clock and counters that did not reset.
RATES = {
    "readKiBs": ("diskBytesRead", 1 / 1024),
    "writeKiBs": ("diskBytesWritten", 1 / 1024),
    "contextSwitches": ("ctxSwitch", 1),
    "faults": ("faults", 1),
    "pageIns": ("vmPageIns", 1),
    "wakeups": ("intWakeups", 1),
    "idleWakeups": ("platIdleWakeups", 1),
    "userCPU": ("cpuTotalUser", 100 / 1e9),
    "systemCPU": ("cpuTotalSystem", 100 / 1e9),
}
NETWORK = {
    "rxKiBs": ("net.rx.bytes", 1 / 1024),
    "txKiBs": ("net.tx.bytes", 1 / 1024),
    "rxPackets": ("net.rx.packets", 1),
    "txPackets": ("net.tx.packets", 1),
}
ENERGY = {
    "energy": "energy.cost",
    "energyCPU": "energy.cpu.cost",
    "energyGPU": "energy.gpu.cost",
    "energyDisplay": "energy.display.cost",
    "energyNetwork": "energy.networking.cost",
}


def number(v):
    return v if type(v) in (float, int) and math.isfinite(v) and v >= 0 else None


def rates(fields, now, row, previous):
    values = {}
    if previous is None or now <= previous[0]:
        return values
    prev_time, prev = previous
    for name, (key, scale) in fields.items():
        a, b = number(prev.get(key)), number(row.get(key))
        if a is not None and b is not None and b >= a:
            values[name] = round((b - a) * 1000 * scale / (now - prev_time), 4)
    return values


def cpu_row(item):
    data = {
        "cpu": number(item.get("cpuUsage")),
        "threads": number(item.get("threadCount")),
        "running": number(item.get("numRunning")),
    }
    for name, field in (
        ("footprint", "physFootprint"),
        ("resident", "memResidentSize"),
        ("compressed", "memCompressed"),
        ("anonymous", "memAnon"),
        ("purgeable", "memPurgeable"),
        ("virtual", "memVirtualSize"),
    ):
        v = number(item.get(field))
        data[name] = round(v / MIB, 3) if v is not None else None
    return data


def gpu_row(item):
    return {
        name: number(item.get(key))
        for name, key in [
            ("fps", "CoreAnimationFramesPerSecond"),
            ("gpu", "Device Utilization %"),
            ("renderer", "Renderer Utilization %"),
            ("tiler", "Tiler Utilization %"),
        ]
    }


def for_pid(batch, pid):
    if not isinstance(batch, dict):
        return None
    item = batch.get(pid) or batch.get(str(pid))
    if isinstance(item, dict) and item.get("pid", pid) == pid:
        return item
    return None


async def network(dvt, data, epoch_start):
    from pymobiledevice3.services.dvt.instruments.network_statistics import NetworkStatistics

    pid = data["pid"]
    prev = None
    async with NetworkStatistics(dvt, [pid]) as svc:
        async for batch in svc:
            item = for_pid(batch, pid)
            if not item or not isinstance(item.get("time"), datetime) or not item["time"].tzinfo:
                continue
            # A reply describes the preceding poll, not the moment we receive it.
            ms = (item["time"].timestamp() - epoch_start) * 1000
            if not 0 <= ms <= data["duration"] * 1000 or (prev is not None and ms <= prev[0]):
                continue
            values = rates(NETWORK, ms, item, prev)
            if values:
                data["network"].append({"ms": round(ms, 3), **values})
            prev = ms, item


async def energy(dvt, data, origin):
    from pymobiledevice3.services.dvt.instruments.energy_monitor import EnergyMonitor

    pid = data["pid"]
    async with EnergyMonitor(dvt, [pid]) as svc:
        first = True
        previous_start = time.perf_counter()
        async for batch in svc:
            received = time.perf_counter()
            ms = (received - origin) * 1e3
            item = for_pid(batch, pid)
            if not first and item and 0 <= ms <= data["duration"] * 1000:
                values = {k: number(item.get(key)) for k, key in ENERGY.items()}
                if any(x is not None for x in values.values()):
                    data["energy"].append({"ms": round(ms, 3), **values})
            first = False
            # Some devices already block for a full interval on every query.
            await asyncio.sleep(max(0, 1 - (received - previous_start)))
            previous_start = time.perf_counter()


# Per-frame fields specified by Apple in “Monitoring your Metal app’s graphics performance”.
HUD = re.compile(r"\bmetal-hud:\s*(\d+)\s*,([\d+eE., \t-]+)\s*$", re.I)


def hud_batch(message):
    match = HUD.search(message)
    if not match or len(match[1]) > 16 or len(match[2]) > 65536:
        return None
    try:
        fields = [float(v) for v in match[2].split(",")]
    except ValueError:
        return None
    if len(fields) < 4 or len(fields) % 2 or any(number(v) is None for v in fields):
        return None
    return {
        "first": int(match[1]),
        "graphicsMB": fields[0],
        "processMB": fields[1],
        "intervals": fields[2::2],
        "gpuTimes": fields[3::2],
    }


def add_hud(batches, pid, entry, received):
    if entry.pid != pid:
        return
    batch = hud_batch(entry.message)
    if not batch:
        return
    if batches and batch["first"] < batches[-1]["first"] + len(batches[-1]["intervals"]):
        return
    batches.append({"receivedMs": round(received, 3), **batch})


async def hud(udid, data, origin):
    from pymobiledevice3.services.os_trace import OsActivityStreamFlag, OsTraceService

    pid = data["pid"]
    async with lockdown_context(udid, autopair=False) as lc, OsTraceService(lc) as oslog:
        async for entry in oslog.syslog(pid=pid, stream_flags=OsActivityStreamFlag.PAYLOAD):
            ms = (time.perf_counter() - origin) * 1e3
            if 0 <= ms <= data["duration"] * 1000:
                add_hud(data["hud"], pid, entry, ms)


async def optional(data, key, coroutine):
    # A missing gauge on a particular iOS version should not discard a good CPU trace.
    try:
        await coroutine
    except Exception as exc:
        data["warnings"].append(f"{key} 采集中断（{type(exc).__name__}）。")
    else:
        data["warnings"].append(f"{key} 提前结束。")
