"""Offline exports from one filtered iPhone recording. All time inputs are milliseconds."""

from collections import Counter, defaultdict
import csv
import json
from pathlib import Path

from . import wpa

SCHEMA = "https://www.speedscope.app/file-format-schema.json"
CHANNELS = {
    "cpu": {
        "cpu": "App CPU (%)",
        "footprint": "Physical footprint (MiB)",
        "resident": "Resident memory (MiB)",
        "threads": "Threads",
        "running": "Runnable threads (numRunning)",
        "userCPU": "User CPU (%)",
        "systemCPU": "System CPU (%)",
        "anonymous": "Anonymous memory (MiB)",
        "compressed": "Compressed memory (MiB)",
        "purgeable": "Purgeable memory (MiB)",
        "virtual": "Virtual size (MiB)",
        "readKiBs": "Disk read (KiB/s)",
        "writeKiBs": "Disk write (KiB/s)",
        "contextSwitches": "Context switches/s",
        "faults": "Page faults/s",
        "pageIns": "Page ins/s",
        "wakeups": "Interrupt wakeups/s",
        "idleWakeups": "Idle wakeups/s",
    },
    "network": {
        "rxKiBs": "Network receive (KiB/s)",
        "txKiBs": "Network send (KiB/s)",
        "rxPackets": "Received packets/s",
        "txPackets": "Sent packets/s",
    },
    "energy": {
        "energy": "Energy cost",
        "energyCPU": "CPU cost",
        "energyGPU": "GPU cost",
        "energyDisplay": "Display cost",
        "energyNetwork": "Network cost",
    },
    "graphics": {
        "fps": "Display CA FPS",
        "gpu": "Device GPU (%)",
        "renderer": "Device renderer (%)",
        "tiler": "Device tiler (%)",
    },
}


POWER_CHANNELS = {
    "systemPowerPctPerHr": "System Power (%/hr)",
    "thermalState": "Thermal State",
    "displayAPL": "Display APL",
    "frameRate": "Power Frame Rate (fps)",
    "brightnessPct": "Display Brightness (%)",
}


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def label(data, tid):
    name = data.get("threadNames", {}).get(str(tid)) or "Thread"
    return f"{name} · {tid}"


def speedscope(data):
    shared = []
    for f in data["frames"]:
        item = {"name": f["name"] if f["client"] or not f["resolved"] else f["module"] + " · " + f["name"]}
        if f["file"] and f["line"] > 0:
            item.update(file=f["file"], line=f["line"])
        shared.append(item)
    threads = defaultdict(list)
    for _, tid, stack in data["samples"]:
        threads[tid].append(stack)
    is_pmi = data.get("samplingMode") == "pmi" or data.get("interval") is None
    weight = int((data.get("pmi") or {}).get("threshold") or 1) if is_pmi else data["interval"]
    unit = "none" if is_pmi else "milliseconds"
    profiles = []
    for tid, stacks in sorted(threads.items(), key=lambda item: -len(item[1])):
        profiles.append(
            dict(
                type="sampled",
                name=label(data, tid),
                unit=unit,
                startValue=0,
                endValue=len(stacks) * weight,
                samples=stacks,
                weights=[weight] * len(stacks),
            )
        )
    title_suffix = (
        f" · PMI CPU ({(data.get('pmi') or {}).get('event', 'PMU')})" if is_pmi else " · sampled CPU"
    )
    return {
        "$schema": SCHEMA,
        "name": data["app"] + title_suffix,
        "activeProfileIndex": 0,
        "shared": {"frames": shared},
        "profiles": profiles,
    }


def trace_events(data):
    pid = data["pid"]
    events = []
    procs = [(0, data["app"])] if pid == 0 else [(pid, data["app"]), (0, "iPhone · device-wide")]
    for process, name in procs:
        events.append(dict(ph="M", name="process_name", pid=process, tid=0, ts=0, args={"name": name}))
    for tid in data.get("threadNames", {}):
        events.append(
            dict(ph="M", name="thread_name", pid=pid, tid=int(tid), ts=0, args={"name": label(data, tid)})
        )
    for at, duration, tid, core, ready in data.get("schedule", []):
        if ready:
            events.append(
                dict(ph="X", pid=pid, tid=tid, ts=at - ready, dur=ready, name="Ready", cat="Runnable")
            )
        events.append(
            dict(ph="X", pid=pid, tid=tid, ts=at, dur=duration, name=f"CPU {core}", cat="Scheduled")
        )
    for section, metrics in CHANNELS.items():
        for row in data.get(section, []):
            for key, name in metrics.items():
                if row.get(key) is not None:
                    events.append(
                        dict(
                            ph="C",
                            pid=0 if section == "graphics" else pid,
                            tid=0,
                            cat=section,
                            name=name,
                            ts=round(row["ms"] * 1000),
                            args={"value": row[key]},
                        )
                    )
    for row in data.get("powerMetrics", []):
        for key, name in POWER_CHANNELS.items():
            if row.get(key) is not None:
                events.append(
                    dict(
                        ph="C",
                        pid=0,
                        tid=0,
                        cat="power",
                        name=name,
                        ts=round(row["ms"] * 1000),
                        args={"value": row[key]},
                    )
                )
    for row in data.get("thermal", []):
        prev_label = row.get("prevLabel") or "Init"
        events.append(
            dict(
                ph="i",
                s="g",
                pid=0,
                tid=0,
                cat="thermal",
                name=f"Thermal: {prev_label} -> {row.get('label', row.get('level'))}",
                ts=round(row["ms"] * 1000),
                args={"level": row.get("level"), "source": row.get("source", "")},
            )
        )
    hitches = data.get("hitches") or {}
    for ev in hitches.get("events", []):
        events.append(
            dict(
                ph="X",
                pid=0,
                tid=0,
                cat="hitch",
                name=f"Animation Hitch ({ev.get('severity', 'Low')})",
                ts=round(ev["ms"] * 1000),
                dur=max(1, round(ev["durMs"] * 1000)),
                args={
                    "frameDropCount": ev.get("frameDropCount"),
                    "kind": ev.get("kind"),
                    "frameId": ev.get("frameId"),
                },
            )
        )
    for span in hitches.get("renderSpans", [])[:5000]:
        events.append(
            dict(
                ph="X",
                pid=0,
                tid=span.get("tid", 0),
                cat="CA Render",
                name="CA Server Render",
                ts=round(span["ms"] * 1000),
                dur=max(1, round(span["durMs"] * 1000)),
                args={"cpu": span.get("cpu")},
            )
        )
    metal_trace = data.get("metalTrace") or {}
    for span in metal_trace.get("spans", [])[:8000]:
        events.append(
            dict(
                ph="X",
                pid=0,
                tid=span.get("tid", 0),
                cat="Metal/AGX",
                name=span["stage"],
                ts=round(span["ms"] * 1000),
                dur=max(1, round(span["durMs"] * 1000)),
                args={"id": span.get("id"), "cpu": span.get("cpu")},
            )
        )
    gpu_ctrs = data.get("gpuCounters") or {}
    for row in (gpu_ctrs.get("samples") or [])[:5000]:
        if row.get("ms") is None:
            continue
        ts_us = round(row["ms"] * 1000)
        for key, val in row.items():
            if key in ("ms", "GRC_TIMESTAMP") or not isinstance(val, (int, float)):
                continue
            events.append(
                dict(ph="C", pid=0, tid=0, cat="gpu-counters", name=key, ts=ts_us, args={"value": val})
            )
    aps_tl = gpu_ctrs.get("apsTimeline") or []
    if aps_tl:
        freq_by_ts: dict[int, list[float]] = {}
        for pt in aps_tl[:20_000]:
            ms_val = pt.get("ms")
            freq_val = pt.get("gpuFreqMHz")
            if ms_val is None or not isinstance(freq_val, (int, float)):
                continue
            freq_by_ts.setdefault(round(ms_val * 1000), []).append(float(freq_val))
        for ts_us in sorted(freq_by_ts)[:5000]:
            vals = freq_by_ts[ts_us]
            events.append(
                dict(
                    ph="C",
                    pid=0,
                    tid=0,
                    cat="gpu-aps",
                    name="GPU Core Frequency (MHz)",
                    ts=ts_us,
                    args={"MHz": round(sum(vals) / len(vals), 2)},
                )
            )
    cpu_ctrs = data.get("cpuCounters") or {}
    for row in (cpu_ctrs.get("timeseries") or [])[:5000]:
        ms_val = row.get("ms")
        if ms_val is None:
            continue
        ts_us = round(float(ms_val) * 1000)
        for key, val in row.items():
            if key == "ms" or not isinstance(val, (int, float)):
                continue
            events.append(
                dict(ph="C", pid=0, tid=0, cat="cpu-counters", name=f"CPU PMC · {key}", ts=ts_us, args={"delta": val})
            )
    hangs = data.get("hangs") or {}
    for ev in (hangs.get("events") or [])[:5000]:
        events.append(
            dict(
                ph="X",
                pid=pid,
                tid=ev.get("tid", 0),
                cat="hang",
                name=f"{ev.get('severity', 'Hang')} ({ev.get('durMs')} ms)",
                ts=round(ev["ms"] * 1000),
                dur=max(1, round(ev["durMs"] * 1000)),
                args={"severity": ev.get("severity"), "cpu": ev.get("cpu"), "code": ev.get("code")},
            )
        )
    for ev in (data.get("httpTransactions") or [])[:5000]:
        events.append(
            dict(
                ph="i",
                s="p",
                pid=ev.get("pid") if isinstance(ev.get("pid"), int) else pid,
                tid=0,
                cat="http",
                name=f"HTTP · {ev.get('name') or ev.get('category') or 'Transaction'}",
                ts=round(ev["ms"] * 1000),
                args=ev.get("metrics") or {},
            )
        )
    rt = data.get("runtimeTrace") or {}
    for span in (rt.get("spans") or [])[:5000]:
        events.append(
            dict(
                ph="X",
                pid=pid,
                tid=span.get("tid", 0),
                cat=f"runtime-{span.get('domain', 'other')}",
                name=str(span.get("domain", "runtime")).upper(),
                ts=round(span["ms"] * 1000),
                dur=max(1, round(span["durMs"] * 1000)),
                args={"cpu": span.get("cpu")},
            )
        )
    # A sample describes one instant, not the interval from it to the next sample.
    frames = data["frames"]
    for ms, tid, stack in data["samples"]:
        leaf = frames[stack[-1]]
        closest = next((frames[n] for n in reversed(stack) if frames[n]["client"]), None)
        args = {"module": leaf["module"], "frames": " > ".join(frames[n]["name"] for n in stack)}
        if closest:
            args["App function"] = closest["name"]
            if closest["file"] and closest["line"]:
                args["source"] = closest["file"] + ":" + str(closest["line"])
        events.append(
            dict(
                ph="i",
                s="t",
                ts=round(ms * 1000),
                pid=pid,
                tid=tid,
                name=leaf["name"],
                cat="CPU sample",
                args=args,
            )
        )
    events.sort(key=lambda e: e["ts"])
    return {"traceEvents": events, "displayTimeUnit": "ms"}


def folded(data):
    counts = Counter()
    for _, tid, stack in data["samples"]:
        parts = [label(data, tid), *(data["frames"][n]["name"] for n in stack)]
        line = ";".join(s.replace(";", "；").replace("\r", " ").replace("\n", " ") for s in parts)
        counts[line] += 1
    return "".join(f"{key} {n}\n" for key, n in counts.most_common())


def write_csv(data, output):
    with (output / "counters.csv").open("x", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        keys = [col for channels in CHANNELS.values() for col in channels]
        writer.writerow(
            ["ms", "scope", "source", *(name for metrics in CHANNELS.values() for name in metrics.values())]
        )
        rows = [(r["ms"], sec, r) for sec in CHANNELS for r in data.get(sec, [])]
        for t, sec, row in sorted(rows, key=lambda r: r[0]):
            writer.writerow(
                [t, "device" if sec == "graphics" else "process", sec, *(row.get(k) for k in keys)]
            )
    if data.get("hud"):
        with (output / "hud-frames.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["frame", "present_ms", "gpu_ms", "batch_received_ms", "graphics_MB", "process_MB"]
            )
            for b in data["hud"]:
                for index, (dt, gpu) in enumerate(zip(b["intervals"], b["gpuTimes"], strict=True)):
                    writer.writerow(
                        [b["first"] + index, dt, gpu, b["receivedMs"], b["graphicsMB"], b["processMB"]]
                    )
    if data.get("schedule"):
        with (output / "schedule.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["start_us", "on_cpu_us", "tid", "cpu", "ready_before_us"])
            writer.writerows(data["schedule"])
    if data.get("powerMetrics"):
        with (output / "power-metrics.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(
                [
                    "ms",
                    "system_power_pct_per_hr",
                    "thermal_state",
                    "thermal_label",
                    "charging",
                    "usb_diagnostic_only",
                    "display_apl",
                    "frame_rate",
                    "brightness_pct",
                ]
            )
            for row in data["powerMetrics"]:
                writer.writerow(
                    [
                        row.get("ms"),
                        row.get("systemPowerPctPerHr"),
                        row.get("thermalState"),
                        row.get("thermalLabel"),
                        row.get("charging"),
                        row.get("usbDiagnosticOnly"),
                        row.get("displayAPL"),
                        row.get("frameRate"),
                        row.get("brightnessPct"),
                    ]
                )
    if data.get("thermal"):
        with (output / "thermal.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", "prev_level", "prev_label", "level", "label", "source"])
            for row in data["thermal"]:
                writer.writerow(
                    [
                        row.get("ms"),
                        row.get("prevLevel"),
                        row.get("prevLabel"),
                        row.get("level"),
                        row.get("label"),
                        row.get("source"),
                    ]
                )
    if (data.get("hitches") or {}).get("events"):
        with (output / "hitches.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", "duration_ms", "frame_drop_count", "severity", "kind", "frame_id"])
            for row in data["hitches"]["events"]:
                writer.writerow(
                    [
                        row.get("ms"),
                        row.get("durMs"),
                        row.get("frameDropCount"),
                        row.get("severity"),
                        row.get("kind"),
                        row.get("frameId"),
                    ]
                )
    if (data.get("metalTrace") or {}).get("spans"):
        with (output / "metal-trace.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", "duration_ms", "stage", "id", "cpu", "tid"])
            for row in data["metalTrace"]["spans"]:
                writer.writerow(
                    [row.get("ms"), row.get("durMs"), row.get("stage"), row.get("id"), row.get("cpu"), row.get("tid")]
                )
    if (data.get("gpuCounters") or {}).get("samples"):
        samples = data["gpuCounters"]["samples"]
        cols = list(dict.fromkeys(k for r in samples for k in r.keys()))
        with (output / "gpu-counters.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(cols)
            for row in samples:
                writer.writerow([row.get(c) for c in cols])
    if (data.get("gpuCounters") or {}).get("apsTimeline"):
        with (output / "gpu-aps-timeline.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", "ring_buffer", "sys_ticks", "usc_ticks", "gpu_freq_mhz"])
            for row in data["gpuCounters"]["apsTimeline"]:
                writer.writerow(
                    [
                        row.get("ms"),
                        row.get("ringBuffer"),
                        row.get("sysTicks"),
                        row.get("uscTicks"),
                        row.get("gpuFreqMHz"),
                    ]
                )
    derived_ctrs = ((data.get("gpuCounters") or {}).get("derivedCounters") or {}).get("counters")
    if isinstance(derived_ctrs, dict) and derived_ctrs:
        with (output / "gpu-derived-counters.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["category", "display_name", "name", "value", "value_pct", "unit", "source"])
            for name, info in sorted(
                derived_ctrs.items(), key=lambda kv: (str(kv[1].get("category") or ""), str(kv[0]))
            ):
                writer.writerow(
                    [
                        info.get("category"),
                        info.get("displayName"),
                        name,
                        info.get("value"),
                        info.get("valuePct"),
                        info.get("unit"),
                        info.get("source"),
                    ]
                )
    cpu_ctrs = data.get("cpuCounters") or {}
    cpu_events = list(cpu_ctrs.get("events") or [])
    cpu_ts = cpu_ctrs.get("timeseries") or []
    cpu_totals = cpu_ctrs.get("totals") or {}
    if cpu_ts or (cpu_events and any(cpu_totals.get(e, 0) for e in cpu_events)):
        with (output / "cpu-counters.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", *cpu_events])
            if cpu_ts:
                for row in cpu_ts:
                    writer.writerow([row.get("ms"), *(row.get(e, 0) for e in cpu_events)])
            else:
                writer.writerow(["TOTAL", *(cpu_totals.get(e, 0) for e in cpu_events)])
    recount_metrics = (cpu_ctrs.get("recount") or {}).get("metrics")
    if recount_metrics:
        with (output / "cpu-recount.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["mode", "name", "display_name", "value", "aggregation", "by_cluster"])
            rmode = (cpu_ctrs.get("recount") or {}).get("mode")
            for m in recount_metrics:
                writer.writerow(
                    [
                        rmode,
                        m.get("name"),
                        m.get("displayName"),
                        m.get("value"),
                        m.get("aggregation"),
                        json.dumps(m["byCluster"], ensure_ascii=False) if m.get("byCluster") else "",
                    ]
                )
    if (data.get("hangs") or {}).get("events"):
        with (output / "hangs.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", "duration_ms", "severity", "tid", "cpu", "code"])
            for row in data["hangs"]["events"]:
                writer.writerow(
                    [row.get("ms"), row.get("durMs"), row.get("severity"), row.get("tid"), row.get("cpu"), row.get("code")]
                )
    if (data.get("syscalls") or {}).get("topSyscalls"):
        with (output / "syscalls.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["kind", "syscall_number", "count", "total_ms", "max_ms"])
            for row in data["syscalls"]["topSyscalls"]:
                writer.writerow(
                    [row.get("kind"), row.get("syscallNumber"), row.get("count"), row.get("totalMs"), row.get("maxMs")]
                )
    if (data.get("vmFaults") or {}).get("byFaultType"):
        with (output / "vm-faults.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["fault_type", "count", "total_ms", "max_ms"])
            for ftype, stats in data["vmFaults"]["byFaultType"].items():
                writer.writerow([ftype, stats.get("count"), stats.get("totalMs"), stats.get("maxMs")])
    if data.get("httpTransactions"):
        with (output / "http-transactions.csv").open("x", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(["ms", "pid", "category", "name", "event_type", "metrics_json"])
            for row in data["httpTransactions"]:
                writer.writerow(
                    [
                        row.get("ms"),
                        row.get("pid"),
                        row.get("category"),
                        row.get("name"),
                        row.get("eventType"),
                        json.dumps(row.get("metrics") or {}, ensure_ascii=False),
                    ]
                )


def html(data):
    payload = encode(data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return Path(__file__).with_name("report.html.in").read_text(encoding="utf8").replace("__DATA__", payload)


def save(data, output):
    output.mkdir(parents=True, exist_ok=False)
    (output / "capture.json").write_text(encode(data), encoding="utf8")
    write_csv(data, output)
    (output / "perfetto.json").write_text(encode(trace_events(data)), encoding="utf8")
    if data["samples"]:
        wpa.write(data, output)
        (output / "cpu.speedscope.json").write_text(encode(speedscope(data)), encoding="utf8")
        (output / "cpu.folded").write_text(folded(data), encoding="utf8")
    (output / "report.html").write_text(html(data), encoding="utf8")
