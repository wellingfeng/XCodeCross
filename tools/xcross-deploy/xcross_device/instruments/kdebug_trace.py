"""Inline kdebug telemetry trackers (Thermal, Animation Hitches, Metal System Trace)
and `.ktrace` v3 (`0x55aa0300`) chunk reader.

All live kdebug decoding runs inline via `KdbufDemux` without persisting raw,
system-wide `kd_buf` streams. Every kdebug class/subclass/code constant and
hitch classification formula below is grounded in Xcode 27.2 Instruments
modeling rules and verified live on iOS 26.0.1.
"""

from __future__ import annotations

import asyncio
import plistlib
import struct
import uuid
from collections import Counter
from typing import Any, Optional

from . import cpu_counters, scheduling

# KDBG_CODE(class, subclass, code) == (class << 24) | (subclass << 16) | (code << 2)
def kdbg_code(cls: int, sub: int, code: int) -> int:
    return ((cls & 0xFF) << 24) | ((sub & 0xFF) << 16) | ((code & 0x3FFF) << 2)


# CoreProfileSessionTap kdebug filter masks (class/subclass high 16 bits)
THERMAL_FILTER = 0x2B650000
CA_FILTERS = {0x31CA0000, 0x31D00000}
METAL_FILTER = 0x85FF0000
PMI_PERF_FILTER = 0x25FF0000
BSD_SYSCALL_FILTER = 0x040C0000
MACH_SYSCALL_FILTER = 0x010C0000
SYSCALL_FILTERS = {BSD_SYSCALL_FILTER, MACH_SYSCALL_FILTER}
VM_FAULT_FILTER = 0x01300000
HANG_FILTER = 0x21110000
ANE_FILTERS = {0x061B0000, 0x2B240000}
GCD_FILTER = 0x2E020000
DYLD_FILTERS = {0x1F070000, 0x1F080000}

# Xcode Instruments Hang severity thresholds (milliseconds)
MICROHANG_MS = 250.0
HANG_MS = 500.0
SEVERE_HANG_MS = 2000.0

VM_FAULT_LABELS: dict[int, str] = {
    0x00: "ZeroFill",
    0x01: "PageIn",
    0x02: "CopyOnWrite",
    0x03: "PageCacheHit",
    0x04: "Lite",
    0x05: "Compressed",
    0x06: "CompressorDecompress",
}

# 1. Thermal pressure transitions (class 0x2b, subclass 0x65, code 0x3)
THERMAL_PRESSURE_CODE = kdbg_code(0x2B, 0x65, 0x3)
THERMAL_PRESSURE_LABELS: dict[int, str] = {
    0: "Nominal",
    10: "Fair",
    20: "Serious",
    30: "Critical",
    40: "Critical",
    50: "Critical",
    100: "Unknown",
}

# 2. Core Animation & Animation Hitches (class 0x31, subclass 0xca)
CA_VSYNC = kdbg_code(0x31, 0xCA, 0x0)
CA_SERVER_RENDER = kdbg_code(0x31, 0xCA, 0x2)
CA_SERVER_DECODE = kdbg_code(0x31, 0xCA, 0x3)
CA_DISPLAY_LINK_TIMER = kdbg_code(0x31, 0xCA, 0xA)
CA_DISPLAY_LINK_DISPATCH = kdbg_code(0x31, 0xCA, 0x32)
CA_CLIENT_BUFFER_WAIT = kdbg_code(0x31, 0xCA, 0x50)
CA_CLIENT_METAL_PRESENTED = kdbg_code(0x31, 0xCA, 0x51)
CA_METAL_PRESENT_REQUEST = kdbg_code(0x31, 0xCA, 0x54)
CA_METAL_LAYER_COMPOSITED = kdbg_code(0x31, 0xCA, 0x55)
CA_SERVER_FRAME_STALL = kdbg_code(0x31, 0xCA, 0x78)  # 0x31ca01e0
CA_SERVER_FRAME_STALL_INFO = kdbg_code(0x31, 0xCA, 0x91)  # 0x31ca0244

# 3. Metal System Trace & Apple AGX GPU (class 0x85)
# Metal Client (subclasses 0x1, 0x8)
MTL_CLIENT_CMD_BUF_COMPLETED = (kdbg_code(0x85, 0x1, 0x4), kdbg_code(0x85, 0x8, 0x4))
MTL_CLIENT_CMD_BUF_SCHEDULED = (kdbg_code(0x85, 0x1, 0x5), kdbg_code(0x85, 0x8, 0x5))
MTL_CLIENT_CMD_BUF_CREATED = (kdbg_code(0x85, 0x1, 0x6), kdbg_code(0x85, 0x8, 0x6))
MTL_CLIENT_CMD_BUF_COMMITTED = (kdbg_code(0x85, 0x1, 0x7), kdbg_code(0x85, 0x8, 0x7))
MTL_CLIENT_ENCODER_CREATED = (kdbg_code(0x85, 0x1, 0x8), kdbg_code(0x85, 0x8, 0x8))
MTL_CLIENT_ENCODER_FINISHED = (kdbg_code(0x85, 0x1, 0x9), kdbg_code(0x85, 0x8, 0x9))

# AGX Hardware Kicks (subclass 0x90)
AGX_VERTEX_KICK_START = kdbg_code(0x85, 0x90, 0x0)
AGX_VERTEX_KICK_END = kdbg_code(0x85, 0x90, 0x1)
AGX_FRAGMENT_KICK_START = kdbg_code(0x85, 0x90, 0x4)
AGX_FRAGMENT_KICK_END = kdbg_code(0x85, 0x90, 0x17)
AGX_COMPUTE_KICK_START = kdbg_code(0x85, 0x90, 0x7)
AGX_COMPUTE_KICK_END = kdbg_code(0x85, 0x90, 0x8)
AGX_TAOOM = kdbg_code(0x85, 0x90, 0x1C)
AGX_VERTEX_DEQUEUED = kdbg_code(0x85, 0x90, 0x25)
AGX_FRAGMENT_DEQUEUED = kdbg_code(0x85, 0x90, 0x26)
AGX_COMPUTE_DEQUEUED = kdbg_code(0x85, 0x90, 0x27)

# AGX Host Submissions (subclass 0x93)
AGX_SUBMIT_3D = kdbg_code(0x85, 0x93, 0x30B)
AGX_SUBMIT_TA = kdbg_code(0x85, 0x93, 0x30C)
AGX_SUBMIT_CL = kdbg_code(0x85, 0x93, 0x30D)

# MetalFX (subclass 0xC2)
METALFX_CODES = {
    kdbg_code(0x85, 0xC2, 0x0): "MetalFX Encode",
    kdbg_code(0x85, 0xC2, 0x1): "MetalFX CmdBuffer",
    kdbg_code(0x85, 0xC2, 0x2): "MetalFX MPSGraph",
    kdbg_code(0x85, 0xC2, 0x3): "MetalFX Prewarm",
}

# .ktrace v3 magic & TLV chunk tags
KTRACE_MAGIC_V3 = 0x55AA0300
KTRACE_TAG_STACKSHOT = 0x8002
KTRACE_TAG_MACHINE = 0x8006
KTRACE_TAG_IOKIT = 0x8008
KTRACE_TAG_TIMEBASE = 0x8013
KTRACE_CHUNK_HEADER = struct.Struct("<IIQ")

MAX_THERMAL_EVENTS = 10_000
MAX_HITCH_EVENTS = 10_000
MAX_RENDER_SPANS = 20_000
MAX_METAL_SPANS = 20_000
MAX_HANG_EVENTS = 5_000
MAX_RUNTIME_SPANS = 10_000


def _percentile(sorted_values: list[float], p: float) -> Optional[float]:
    if not sorted_values:
        return None
    idx = max(0, min(len(sorted_values) - 1, int(len(sorted_values) * p + 0.999999) - 1))
    return round(sorted_values[idx], 3)


def classify_hitch(hitch_duration_ms: float, refresh_interval_ms: float) -> tuple[float, str]:
    """Exact Xcode Hitches CLIPS frame-drop severity formula.

    `frame_drop_count = hitch_duration / refresh_interval`
    `> 2 -> "High"`, `> 1 -> "Moderate"`, else `"Low"`.
    """
    if refresh_interval_ms <= 0:
        return 0.0, "Low"
    drops = max(0.0, float(hitch_duration_ms)) / float(refresh_interval_ms)
    if drops > 2.0:
        severity = "High"
    elif drops > 1.0:
        severity = "Moderate"
    else:
        severity = "Low"
    return round(drops, 3), severity


def classify_render_hitch(
    render_duration_ms: float, refresh_interval_ms: float, buffer_count: int = 3
) -> tuple[float, str]:
    """Exact Xcode Hitches CLIPS render-stage baseline formula.

    `baseline = ((buffer_count - 1) / 2) * refresh_interval`
    `<= baseline -> "Low"`, `>= 2 * baseline -> "High"`, else `"Moderate"`.
    """
    if refresh_interval_ms <= 0 or buffer_count <= 1:
        return 0.0, "Low"
    baseline = ((buffer_count - 1) / 2.0) * float(refresh_interval_ms)
    dur = float(render_duration_ms)
    if dur <= baseline:
        severity = "Low"
    elif dur >= 2.0 * baseline:
        severity = "High"
    else:
        severity = "Moderate"
    return round(baseline, 3), severity


def compute_hitch(
    earliest_ms: float,
    acceptable_latency_ms: float,
    presentation_ms: float,
    refresh_interval_ms: float,
) -> dict[str, Any]:
    """Compute hitch duration and severity from presentation timestamps (CLIPS formula)."""
    expected_ms = float(earliest_ms) + float(acceptable_latency_ms)
    hitch_ms = max(0.0, float(presentation_ms) - expected_ms)
    drops, severity = classify_hitch(hitch_ms, refresh_interval_ms)
    return {
        "expectedMs": round(expected_ms, 3),
        "hitchDurationMs": round(hitch_ms, 3),
        "frameDropCount": drops,
        "severity": severity,
    }


class ThermalTracker:
    """Decode `0x2b, 0x65, 0x3` thermal pressure level transitions inline."""

    def __init__(self, start_ticks: int, ms_per_tick: float, duration: float):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.end = start_ticks + duration * 1000.0 / ms_per_tick
        self.events: list[dict[str, Any]] = []

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        if code != THERMAL_PRESSURE_CODE or ts < self.start or ts > self.end:
            return
        if len(self.events) >= MAX_THERMAL_EVENTS:
            return
        ms = round((ts - self.start) * self.ms_per_tick, 3)
        self.events.append(
            {
                "ms": ms,
                "prevLevel": int(a),
                "prevLabel": THERMAL_PRESSURE_LABELS.get(int(a), f"Unknown({int(a)})"),
                "level": int(b),
                "label": THERMAL_PRESSURE_LABELS.get(int(b), f"Unknown({int(b)})"),
                "source": "kdebug",
            }
        )

    def finish(self, data: dict[str, Any], extra_events: Optional[list[dict[str, Any]]] = None) -> None:
        merged = list(self.events)
        if extra_events:
            merged.extend(extra_events)
        merged.sort(key=lambda e: e["ms"])
        data["thermal"] = merged


class HitchTracker:
    """Decode Core Animation VSync, Server Render/Decode, and Frame Stall kdebug events."""

    def __init__(self, start_ticks: int, ms_per_tick: float, duration: float):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.duration = float(duration)
        self.end = start_ticks + duration * 1000.0 / ms_per_tick

        self.vsync_count = 0
        self._last_vsync_ts: Optional[int] = None
        self._refresh_samples_ms: list[float] = []
        self._recent_refresh_ms: list[float] = []
        self._open_render: dict[int, int] = {}
        self._open_decode: dict[int, int] = {}
        self._open_stall: dict[int, tuple[int, int, int]] = {}
        self.render_spans: list[dict[str, Any]] = []
        self.decode_spans: list[dict[str, Any]] = []
        self.hitch_events: list[dict[str, Any]] = []
        self.display_link_count = 0
        self.truncated = False

    def _refresh_interval_ms(self) -> float:
        if not self._refresh_samples_ms:
            return 1000.0 / 60.0
        s = sorted(self._refresh_samples_ms)
        return s[len(s) // 2]

    def _current_refresh_interval_ms(self) -> float:
        """Current instantaneous refresh period (supports ProMotion 10–120 Hz variable refresh)."""
        if self._recent_refresh_ms:
            s = sorted(self._recent_refresh_ms)
            return s[len(s) // 2]
        return self._refresh_interval_ms()

    def _record_refresh_sample(self, interval_ms: float) -> None:
        # 2.0..120.0 ms covers 8.3 Hz (ProMotion 10 Hz idle) through 500 Hz displays.
        if 2.0 <= interval_ms <= 120.0:
            if len(self._refresh_samples_ms) < 512:
                self._refresh_samples_ms.append(interval_ms)
            self._recent_refresh_ms.append(interval_ms)
            if len(self._recent_refresh_ms) > 5:
                del self._recent_refresh_ms[0]

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        if (code & 0xFFFF0000) != 0x31CA0000 or ts < self.start or ts > self.end:
            return
        if code == CA_VSYNC:
            self.vsync_count += 1
            if c > 0:
                self._record_refresh_sample(c * self.ms_per_tick)
            elif self._last_vsync_ts is not None and ts > self._last_vsync_ts:
                self._record_refresh_sample((ts - self._last_vsync_ts) * self.ms_per_tick)
            self._last_vsync_ts = ts
        elif code == CA_DISPLAY_LINK_TIMER:
            self.display_link_count += 1
        elif code == CA_SERVER_RENDER:
            if flags == 1:
                self._open_render[tid] = ts
            elif flags == 2:
                begin = self._open_render.pop(tid, None)
                if begin is not None and ts >= begin:
                    if len(self.render_spans) < MAX_RENDER_SPANS:
                        self.render_spans.append(
                            {
                                "ms": round((begin - self.start) * self.ms_per_tick, 3),
                                "durMs": round((ts - begin) * self.ms_per_tick, 3),
                                "cpu": cpu,
                                "tid": tid,
                            }
                        )
                    else:
                        self.truncated = True
        elif code == CA_SERVER_DECODE:
            if flags == 1:
                self._open_decode[tid] = ts
            elif flags == 2:
                begin = self._open_decode.pop(tid, None)
                if begin is not None and ts >= begin and len(self.decode_spans) < MAX_RENDER_SPANS:
                    self.decode_spans.append(
                        {
                            "ms": round((begin - self.start) * self.ms_per_tick, 3),
                            "durMs": round((ts - begin) * self.ms_per_tick, 3),
                            "cpu": cpu,
                            "tid": tid,
                        }
                    )
        elif code == CA_SERVER_FRAME_STALL:
            if flags == 1:
                self._open_stall[a or tid] = (ts, b, c)
            elif flags == 2:
                opened = self._open_stall.pop(a or tid, None)
                if opened is not None and ts >= opened[0]:
                    self._record_hitch(opened[0], ts, kind="server-frame-stall", frame_id=a)
            elif flags == 0:
                # Single-point stall event where arg2/arg3 may hold stall ticks.
                dur_ticks = b if b > 0 else c
                dur_ms = dur_ticks * self.ms_per_tick if dur_ticks > 0 else self._refresh_interval_ms()
                self._record_hitch_ms((ts - self.start) * self.ms_per_tick, dur_ms, "server-frame-stall", a)
        elif code == CA_SERVER_FRAME_STALL_INFO:
            # Frame stall detail: arg1=frame_id, arg2=hitch_ticks (when non-zero).
            if b > 0:
                dur_ms = b * self.ms_per_tick
                if 0.1 <= dur_ms <= 60_000.0:
                    self._record_hitch_ms(
                        (ts - self.start) * self.ms_per_tick, dur_ms, "server-frame-stall-info", a
                    )

    def _record_hitch(self, begin_ts: int, end_ts: int, *, kind: str, frame_id: int) -> None:
        self._record_hitch_ms(
            (begin_ts - self.start) * self.ms_per_tick,
            (end_ts - begin_ts) * self.ms_per_tick,
            kind,
            frame_id,
        )

    def _record_hitch_ms(self, start_ms: float, dur_ms: float, kind: str, frame_id: int) -> None:
        if dur_ms <= 0 or len(self.hitch_events) >= MAX_HITCH_EVENTS:
            if len(self.hitch_events) >= MAX_HITCH_EVENTS:
                self.truncated = True
            return
        refresh = self._current_refresh_interval_ms()
        drops, severity = classify_hitch(dur_ms, refresh)
        self.hitch_events.append(
            {
                "ms": round(start_ms, 3),
                "durMs": round(dur_ms, 3),
                "frameDropCount": drops,
                "severity": severity,
                "kind": kind,
                "frameId": int(frame_id),
            }
        )

    def finish(self, data: dict[str, Any]) -> None:
        refresh_ms = round(self._refresh_interval_ms(), 3) if self._refresh_samples_ms else None
        refresh_hz = round(1000.0 / refresh_ms, 2) if refresh_ms else None
        min_hz: Optional[float] = None
        max_hz: Optional[float] = None
        variable_refresh = False
        if self._refresh_samples_ms:
            rates = [1000.0 / iv for iv in self._refresh_samples_ms if iv > 0]
            if rates:
                min_hz = round(min(rates), 2)
                max_hz = round(max(rates), 2)
                variable_refresh = (max_hz - min_hz) >= 5.0
        render_durs = sorted(s["durMs"] for s in self.render_spans)
        self.hitch_events.sort(key=lambda e: e["ms"])
        self.render_spans.sort(key=lambda s: s["ms"])
        sev = Counter(e["severity"] for e in self.hitch_events)
        total_hitch_ms = round(sum(e["durMs"] for e in self.hitch_events), 3)
        data["hitches"] = {
            "refreshIntervalMs": refresh_ms,
            "refreshRateHz": refresh_hz,
            "minRefreshHz": min_hz,
            "maxRefreshHz": max_hz,
            "variableRefresh": variable_refresh,
            "vsyncCount": self.vsync_count,
            "displayLinkCount": self.display_link_count,
            "serverRenderCount": len(self.render_spans),
            "serverRenderP50Ms": _percentile(render_durs, 0.50),
            "serverRenderP95Ms": _percentile(render_durs, 0.95),
            "serverRenderMaxMs": round(render_durs[-1], 3) if render_durs else None,
            "serverDecodeCount": len(self.decode_spans),
            "hitchCount": len(self.hitch_events),
            "totalHitchMs": total_hitch_ms,
            "hitchTimeRatioMsPerSec": round(total_hitch_ms / self.duration, 3) if self.duration > 0 else 0.0,
            "severityCounts": {
                "Low": sev.get("Low", 0),
                "Moderate": sev.get("Moderate", 0),
                "High": sev.get("High", 0),
            },
            "truncated": self.truncated,
            "events": self.hitch_events,
            "renderSpans": self.render_spans,
        }


class MetalTraceTracker:
    """Decode class `0x85` Metal Client / IOGPU / AGX Hardware Kicks / MetalFX and CA Present."""

    def __init__(self, start_ticks: int, ms_per_tick: float, duration: float):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.end = start_ticks + duration * 1000.0 / ms_per_tick

        self._open_spans: dict[tuple[str, int], int] = {}
        self.spans: list[dict[str, Any]] = []
        self.stage_counts: Counter[str] = Counter()
        self.driver_event_counts: Counter[str] = Counter()
        self.taoom_count = 0
        self.present_count = 0
        self.metalfx_count = 0
        self.total_events = 0
        self.truncated = False

    def _begin(self, stage: str, key: int, ts: int) -> None:
        self._open_spans[(stage, key)] = ts

    def _end(self, stage: str, key: int, ts: int, *, cpu: int = 0, tid: int = 0) -> None:
        begin = self._open_spans.pop((stage, key), None)
        if begin is None or ts < begin:
            return
        self.stage_counts[stage] += 1
        if len(self.spans) >= MAX_METAL_SPANS:
            self.truncated = True
            return
        self.spans.append(
            {
                "stage": stage,
                "ms": round((begin - self.start) * self.ms_per_tick, 3),
                "durMs": round((ts - begin) * self.ms_per_tick, 3),
                "id": int(key),
                "cpu": cpu,
                "tid": tid,
            }
        )

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        if ts < self.start or ts > self.end:
            return
        cls = (code >> 24) & 0xFF
        if cls == 0x31:
            if code in (CA_CLIENT_METAL_PRESENTED, CA_METAL_PRESENT_REQUEST, CA_METAL_LAYER_COMPOSITED):
                self.present_count += 1
                self.stage_counts["CA Metal Present"] += 1
            return
        if cls != 0x85:
            return

        self.total_events += 1
        sub = (code >> 16) & 0xFF

        # 1. AGX Hardware Kicks (0x85, 0x90)
        if code == AGX_VERTEX_KICK_START:
            self._begin("AGX Vertex Kick", a, ts)
        elif code == AGX_VERTEX_KICK_END:
            self._end("AGX Vertex Kick", a, ts, cpu=cpu, tid=tid)
        elif code == AGX_FRAGMENT_KICK_START:
            self._begin("AGX Fragment Kick", a, ts)
        elif code == AGX_FRAGMENT_KICK_END:
            self._end("AGX Fragment Kick", a, ts, cpu=cpu, tid=tid)
        elif code == AGX_COMPUTE_KICK_START:
            self._begin("AGX Compute Kick", a, ts)
        elif code == AGX_COMPUTE_KICK_END:
            self._end("AGX Compute Kick", a, ts, cpu=cpu, tid=tid)
        elif code == AGX_TAOOM:
            self.taoom_count += 1
            self.stage_counts["AGX TAOOM"] += 1
        elif code in (AGX_SUBMIT_3D, AGX_SUBMIT_TA, AGX_SUBMIT_CL):
            label = {
                AGX_SUBMIT_3D: "AGX Submit 3D",
                AGX_SUBMIT_TA: "AGX Submit TA",
                AGX_SUBMIT_CL: "AGX Submit CL",
            }[code]
            self.stage_counts[label] += 1
            if flags == 1:
                self._begin(label, a or tid, ts)
            elif flags == 2:
                self._end(label, a or tid, ts, cpu=cpu, tid=tid)
        # 2. Metal Client CmdBuffer / Encoder (0x85, 0x1 / 0x8)
        elif code in MTL_CLIENT_CMD_BUF_COMMITTED:
            self._begin("Metal CmdBuffer", a, ts)
        elif code in MTL_CLIENT_CMD_BUF_COMPLETED:
            self._end("Metal CmdBuffer", a, ts, cpu=cpu, tid=tid)
        elif code in MTL_CLIENT_ENCODER_CREATED:
            self._begin("Metal Encoder", a or tid, ts)
        elif code in MTL_CLIENT_ENCODER_FINISHED:
            self._end("Metal Encoder", a or tid, ts, cpu=cpu, tid=tid)
        elif code in MTL_CLIENT_CMD_BUF_CREATED:
            self.stage_counts["Metal CmdBuffer Created"] += 1
        elif code in MTL_CLIENT_CMD_BUF_SCHEDULED:
            self.stage_counts["Metal CmdBuffer Scheduled"] += 1
        # 3. MetalFX (0x85, 0xC2)
        elif code in METALFX_CODES:
            label = METALFX_CODES[code]
            self.metalfx_count += 1
            if flags == 1:
                self._begin(label, a or tid, ts)
            elif flags == 2:
                self._end(label, a or tid, ts, cpu=cpu, tid=tid)
            else:
                self.stage_counts[label] += 1
        # 4. IOGPU / AGX driver events (e.g. 0x85,0x09 / 0x85,0x18 / 0x85,0x92 / 0x85,0x93)
        else:
            fn = (code >> 2) & 0x3FFF
            key = f"0x85,{sub:#x},{fn:#x}"
            if flags == 1:
                self._begin(f"IOGPU/AGX {key}", a or tid, ts)
            elif flags == 2:
                self._end(f"IOGPU/AGX {key}", a or tid, ts, cpu=cpu, tid=tid)
            if len(self.driver_event_counts) < 64 or key in self.driver_event_counts:
                self.driver_event_counts[key] += 1

    def finish(self, data: dict[str, Any]) -> None:
        self.spans.sort(key=lambda s: s["ms"])
        by_stage: dict[str, list[float]] = {}
        for span in self.spans:
            by_stage.setdefault(span["stage"], []).append(span["durMs"])
        stages: dict[str, dict[str, Any]] = {}
        for stage, durs in sorted(by_stage.items()):
            durs.sort()
            stages[stage] = {
                "count": len(durs),
                "totalMs": round(sum(durs), 3),
                "p50Ms": _percentile(durs, 0.50),
                "p95Ms": _percentile(durs, 0.95),
                "maxMs": round(durs[-1], 3),
            }
        data["metalTrace"] = {
            "totalEvents": self.total_events,
            "spanCount": len(self.spans),
            "taoomCount": self.taoom_count,
            "presentCount": self.present_count,
            "metalfxCount": self.metalfx_count,
            "stageCounts": dict(self.stage_counts),
            "stages": stages,
            "driverEventCounts": dict(self.driver_event_counts.most_common(20)),
            "truncated": self.truncated,
            "spans": self.spans,
        }


class SyscallTracker:
    """Decode BSD (`0x04, 0x0c`) and Mach (`0x01, 0x0c`) system call spans inline (System Trace)."""

    def __init__(
        self,
        start_ticks: int,
        ms_per_tick: float,
        duration: float,
        *,
        target_tids: Optional[set[int]] = None,
    ):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.end = start_ticks + duration * 1000.0 / ms_per_tick
        self.target_tids = set(target_tids) if target_tids else None

        self._open: dict[tuple[int, int], int] = {}
        self.total_count = 0
        self.bsd_count = 0
        self.mach_count = 0
        self._durations: list[float] = []
        self._by_code: dict[tuple[str, int], list[float]] = {}

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        hi16 = code & 0xFFFF0000
        if hi16 not in SYSCALL_FILTERS or ts < self.start or ts > self.end:
            return
        if self.target_tids is not None and tid not in self.target_tids:
            return
        kind = "bsd" if hi16 == BSD_SYSCALL_FILTER else "mach"
        num = (code >> 2) & 0x3FFF
        if flags == 1:
            self._open[(tid, code)] = ts
        elif flags == 2:
            begin = self._open.pop((tid, code), None)
            dur_ms = (ts - begin) * self.ms_per_tick if (begin is not None and ts >= begin) else 0.0
            self._record(kind, num, dur_ms)
        elif flags == 0:
            self._record(kind, num, 0.0)

    def _record(self, kind: str, num: int, dur_ms: float) -> None:
        self.total_count += 1
        if kind == "bsd":
            self.bsd_count += 1
        else:
            self.mach_count += 1
        if dur_ms >= 0.0 and len(self._durations) < 50_000:
            self._durations.append(dur_ms)
        bucket = self._by_code.setdefault((kind, num), [0, 0.0, 0.0])  # [count, total_ms, max_ms]
        bucket[0] += 1
        bucket[1] += max(0.0, dur_ms)
        if dur_ms > bucket[2]:
            bucket[2] = dur_ms

    def finish(self, data: dict[str, Any]) -> None:
        durs = sorted(self._durations)
        top = [
            {
                "kind": kind,
                "syscallNumber": num,
                "count": int(stats[0]),
                "totalMs": round(float(stats[1]), 3),
                "maxMs": round(float(stats[2]), 3),
            }
            for (kind, num), stats in sorted(
                self._by_code.items(), key=lambda kv: (-kv[1][1], -kv[1][0])
            )[:25]
        ]
        data["syscalls"] = {
            "totalCount": self.total_count,
            "bsdCount": self.bsd_count,
            "machCount": self.mach_count,
            "totalMs": round(sum(float(v[1]) for v in self._by_code.values()), 3),
            "p50Ms": _percentile(durs, 0.50),
            "p95Ms": _percentile(durs, 0.95),
            "maxMs": round(durs[-1], 3) if durs else None,
            "topSyscalls": top,
        }


class VmFaultTracker:
    """Decode Virtual Memory fault kdebug events (`0x01, 0x30`) inline (System Trace)."""

    def __init__(
        self,
        start_ticks: int,
        ms_per_tick: float,
        duration: float,
        *,
        target_tids: Optional[set[int]] = None,
    ):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.end = start_ticks + duration * 1000.0 / ms_per_tick
        self.target_tids = set(target_tids) if target_tids else None

        self._open: dict[tuple[int, int], int] = {}
        self.total_count = 0
        self._durations: list[float] = []
        self._by_type: dict[str, list[float]] = {}

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        if (code & 0xFFFF0000) != VM_FAULT_FILTER or ts < self.start or ts > self.end:
            return
        if self.target_tids is not None and tid not in self.target_tids:
            return
        fn = (code >> 2) & 0x3FFF
        label = VM_FAULT_LABELS.get(fn, f"Fault({fn:#x})")
        if flags == 1:
            self._open[(tid, code)] = ts
        elif flags == 2:
            begin = self._open.pop((tid, code), None)
            dur_ms = (ts - begin) * self.ms_per_tick if (begin is not None and ts >= begin) else 0.0
            self._record(label, dur_ms)
        elif flags == 0:
            self._record(label, 0.0)

    def _record(self, label: str, dur_ms: float) -> None:
        self.total_count += 1
        if dur_ms >= 0.0 and len(self._durations) < 50_000:
            self._durations.append(dur_ms)
        stats = self._by_type.setdefault(label, [0, 0.0, 0.0])
        stats[0] += 1
        stats[1] += max(0.0, dur_ms)
        if dur_ms > stats[2]:
            stats[2] = dur_ms

    def finish(self, data: dict[str, Any]) -> None:
        durs = sorted(self._durations)
        by_type = {
            label: {
                "count": int(s[0]),
                "totalMs": round(float(s[1]), 3),
                "maxMs": round(float(s[2]), 3),
            }
            for label, s in sorted(self._by_type.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
        }
        data["vmFaults"] = {
            "totalCount": self.total_count,
            "totalMs": round(sum(float(v[1]) for v in self._by_type.values()), 3),
            "p50Ms": _percentile(durs, 0.50),
            "p95Ms": _percentile(durs, 0.95),
            "maxMs": round(durs[-1], 3) if durs else None,
            "byFaultType": by_type,
        }


def classify_hang(duration_ms: float) -> Optional[str]:
    """Classify CFRunLoop responsiveness stalls using Xcode Instruments Hang thresholds."""
    if duration_ms >= SEVERE_HANG_MS:
        return "Severe Hang"
    if duration_ms >= HANG_MS:
        return "Hang"
    if duration_ms >= MICROHANG_MS:
        return "Microhang"
    return None


# Active CoreFoundation RunLoop callback subcodes under (0x21, 0x11):
# 0x04..0x0A cover DoSources0, DoObservers, DoTimers, DoBlocks, DoSource0, DoSource1, DoMainQueue.
# Explicitly excludes 0x01..0x03 (outer CFRunLoopRun* calls that include idle mach_msg sleep)
# and 0x0B (kCFRunLoopBeforeWaiting sleep wait).
HANG_ACTIVE_SUBCODES: frozenset[int] = frozenset(range(0x04, 0x0B))


class HangTracker:
    """Detect App Microhangs (>=250 ms), Hangs (>=500 ms), and Severe Hangs (>=2000 ms) from active CFRunLoop callbacks."""

    def __init__(
        self,
        start_ticks: int,
        ms_per_tick: float,
        duration: float,
        *,
        target_tids: Optional[set[int]] = None,
    ):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.end = start_ticks + duration * 1000.0 / ms_per_tick
        self.target_tids = set(target_tids) if target_tids else None

        self._open: dict[tuple[int, int], int] = {}
        self.runloop_iterations = 0
        self.events: list[dict[str, Any]] = []
        self.truncated = False

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        if (code & 0xFFFF0000) != HANG_FILTER or ts < self.start or ts > self.end:
            return
        if self.target_tids is not None and tid not in self.target_tids:
            return
        subcode = (code >> 2) & 0x3FFF
        if subcode not in HANG_ACTIVE_SUBCODES:
            return
        if flags == 1:
            self._open[(tid, code)] = ts
        elif flags == 2:
            begin = self._open.pop((tid, code), None)
            if begin is None or ts < begin:
                return
            self.runloop_iterations += 1
            dur_ms = (ts - begin) * self.ms_per_tick
            severity = classify_hang(dur_ms)
            if severity is None:
                return
            if len(self.events) >= MAX_HANG_EVENTS:
                self.truncated = True
                return
            self.events.append(
                {
                    "ms": round((begin - self.start) * self.ms_per_tick, 3),
                    "durMs": round(dur_ms, 3),
                    "severity": severity,
                    "tid": tid,
                    "cpu": cpu,
                    "code": hex((code >> 2) & 0x3FFF),
                }
            )

    def finish(self, data: dict[str, Any]) -> None:
        self.events.sort(key=lambda e: e["ms"])
        counts = Counter(e["severity"] for e in self.events)
        total_ms = round(sum(e["durMs"] for e in self.events), 3)
        max_ms = round(max((e["durMs"] for e in self.events), default=0.0), 3)
        data["hangs"] = {
            "runloopIterations": self.runloop_iterations,
            "microhangCount": counts.get("Microhang", 0),
            "hangCount": counts.get("Hang", 0),
            "severeHangCount": counts.get("Severe Hang", 0),
            "totalHangCount": len(self.events),
            "totalHangMs": total_ms,
            "maxHangMs": max_ms if self.events else None,
            "truncated": self.truncated,
            "events": self.events,
        }


class RuntimeTraceTracker:
    """Optional lightweight kdebug tracker for ANE, GCD (libdispatch), and dyld events."""

    def __init__(
        self,
        start_ticks: int,
        ms_per_tick: float,
        duration: float,
        *,
        enable_ane: bool = False,
        enable_gcd: bool = False,
        enable_dyld: bool = False,
        target_tids: Optional[set[int]] = None,
    ):
        self.start = start_ticks
        self.ms_per_tick = ms_per_tick
        self.end = start_ticks + duration * 1000.0 / ms_per_tick
        self.enable_ane = enable_ane
        self.enable_gcd = enable_gcd
        self.enable_dyld = enable_dyld
        self.target_tids = set(target_tids) if target_tids else None

        self._open: dict[tuple[str, int, int], int] = {}
        self.counts: Counter[str] = Counter()
        self.span_durs: dict[str, list[float]] = {}
        self.spans: list[dict[str, Any]] = []
        self.truncated = False

    def matches(self, hi16: int) -> Optional[str]:
        if self.enable_ane and hi16 in ANE_FILTERS:
            return "ane"
        if self.enable_gcd and hi16 == GCD_FILTER:
            return "gcd"
        if self.enable_dyld and hi16 in DYLD_FILTERS:
            return "dyld"
        return None

    def event(self, ts: int, code: int, flags: int, cpu: int, tid: int, a: int, b: int, c: int, d: int) -> None:
        domain = self.matches(code & 0xFFFF0000)
        if domain is None or ts < self.start or ts > self.end:
            return
        if self.target_tids is not None and tid not in self.target_tids:
            return
        self.counts[domain] += 1
        key = (domain, tid, code)
        if flags == 1:
            self._open[key] = ts
        elif flags == 2:
            begin = self._open.pop(key, None)
            if begin is None or ts < begin:
                return
            dur_ms = (ts - begin) * self.ms_per_tick
            self.span_durs.setdefault(domain, []).append(dur_ms)
            if len(self.spans) < MAX_RUNTIME_SPANS:
                self.spans.append(
                    {
                        "domain": domain,
                        "ms": round((begin - self.start) * self.ms_per_tick, 3),
                        "durMs": round(dur_ms, 3),
                        "tid": tid,
                        "cpu": cpu,
                    }
                )
            else:
                self.truncated = True

    def finish(self, data: dict[str, Any]) -> None:
        summary: dict[str, Any] = {}
        for domain in ("ane", "gcd", "dyld"):
            enabled = getattr(self, f"enable_{domain}")
            if not enabled:
                continue
            durs = sorted(self.span_durs.get(domain, []))
            summary[domain] = {
                "eventCount": self.counts.get(domain, 0),
                "spanCount": len(durs),
                "totalMs": round(sum(durs), 3),
                "p50Ms": _percentile(durs, 0.50),
                "p95Ms": _percentile(durs, 0.95),
                "maxMs": round(durs[-1], 3) if durs else None,
            }
        data["runtimeTrace"] = {
            "domains": summary,
            "spanCount": len(self.spans),
            "truncated": self.truncated,
            "spans": self.spans,
        }


class KdbufDemux:
    """Composable inline `kd_buf` V2 demuxer for `StreamBuffer`.

    Dispatches raw kernel events to any combination of `Schedule`,
    `ThermalTracker`, `HitchTracker`, `MetalTraceTracker`, `PmcCounterTracker`,
    `SyscallTracker`, `VmFaultTracker`, `HangTracker`, and `RuntimeTraceTracker`,
    while forwarding ONLY kperf/stack records to the buffered byte stream when `stacks=True`.
    """

    def __init__(
        self,
        *,
        stacks: bool,
        schedule: Optional[scheduling.Schedule] = None,
        thermal: Optional[ThermalTracker] = None,
        hitches: Optional[HitchTracker] = None,
        metal: Optional[MetalTraceTracker] = None,
        pmc: Optional[cpu_counters.PmcCounterTracker] = None,
        syscalls: Optional[SyscallTracker] = None,
        vm_faults: Optional[VmFaultTracker] = None,
        hangs: Optional[HangTracker] = None,
        runtime: Optional[RuntimeTraceTracker] = None,
    ):
        from pykdebugparser.kevent import KD_BUF_STRUCT
        from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import (
            RAW_VERSION2_BYTES,
            STACKSHOT_HEADER,
        )

        self.record = KD_BUF_STRUCT
        self.header = RAW_VERSION2_BYTES
        self.shot = STACKSHOT_HEADER
        self.stacks = stacks
        self.schedule = schedule
        self.thermal = thermal
        self.hitches = hitches
        self.metal = metal
        self.pmc = pmc
        self.syscalls = syscalls
        self.vm_faults = vm_faults
        self.hangs = hangs
        self.runtime = runtime
        self.started = False
        self.events_seen = 0

    def _inspect_bplist_header(self, data: bytes) -> None:
        if not self.pmc:
            return
        try:
            parsed = plistlib.loads(data)
        except Exception:
            return
        if not isinstance(parsed, dict):
            return
        cfg = parsed.get("kpc_config")
        classes = parsed.get("kpc_classes")
        if not isinstance(cfg, list):
            for sub in parsed.values():
                if isinstance(sub, dict) and isinstance(sub.get("kpc_config"), list):
                    cfg = sub.get("kpc_config")
                    classes = sub.get("kpc_classes", classes)
                    break
        if isinstance(cfg, list):
            self.pmc.apply_kpc_config_header(cfg, int(classes or 0))

    def select(self, data: bytes) -> bytes:
        if data.startswith(b"bplist"):
            from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import (
                CoreProfileSessionTap,
            )

            CoreProfileSessionTap._raise_if_tap_start_failed(data)
            self._inspect_bplist_header(data)
            return b""
        if data.startswith(self.shot):
            return b""
        offset = 0
        if not self.started:
            from pykdebugparser.kd_buf_parser import (
                KdHeaderV2,
                KdThreadmap,
                RAW_VERSION_SIZE,
                V2_EVENTS_ALIGNMENT,
            )

            if not data.startswith(self.header):
                raise ValueError("内核事件流缺少预期的 kd_buf V2 头")
            header = KdHeaderV2.parse(data[RAW_VERSION_SIZE : RAW_VERSION_SIZE + KdHeaderV2.SIZE])
            offset = RAW_VERSION_SIZE + KdHeaderV2.SIZE + header.number_of_threads * KdThreadmap.SIZE
            offset += -offset % V2_EVENTS_ALIGNMENT
            self.started = True
        if offset > len(data) or (len(data) - offset) % self.record.size:
            raise ValueError("收到不完整的内核事件块")

        keep = bytearray(data[:offset]) if self.stacks else bytearray()
        block = memoryview(data)
        rec_size = self.record.size
        has_any_tracker = bool(
            self.schedule
            or self.thermal
            or self.hitches
            or self.metal
            or self.pmc
            or self.syscalls
            or self.vm_faults
            or self.hangs
            or self.runtime
        )

        for ts, a, b, c, d, tid, debugid, cpu, _ in self.record.iter_unpack(block[offset:]):
            self.events_seen += 1
            code = debugid & 0xFFFFFFFC
            flags = debugid & 0x3
            hi16 = code & 0xFFFF0000
            cls = (code >> 24) & 0xFF
            consumed = False

            if self.schedule and (hi16 == scheduling.MACH_SCHED or code == scheduling.TRACE_LOST_EVENTS):
                if code in (
                    scheduling.MACH_SCHED,
                    scheduling.MACH_STKHANDOFF,
                    scheduling.MACH_MKRUNNABLE,
                    scheduling.TRACE_LOST_EVENTS,
                ):
                    self.schedule.event(ts, code, cpu, tid, a, b)
                consumed = True
            if self.thermal and code == THERMAL_PRESSURE_CODE:
                self.thermal.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.hitches and hi16 in (0x31CA0000, 0x31D00000):
                self.hitches.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.metal and (cls == 0x85 or code in (CA_CLIENT_METAL_PRESENTED, CA_METAL_PRESENT_REQUEST, CA_METAL_LAYER_COMPOSITED)):
                self.metal.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.pmc and hi16 == cpu_counters.PERF_KPC_SUBCLASS:
                self.pmc.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.syscalls and hi16 in SYSCALL_FILTERS:
                self.syscalls.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.vm_faults and hi16 == VM_FAULT_FILTER:
                self.vm_faults.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.hangs and hi16 == HANG_FILTER:
                self.hangs.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True
            if self.runtime and self.runtime.matches(hi16) is not None:
                self.runtime.event(ts, code, flags, cpu, tid, a, b, c, d)
                consumed = True

            if self.stacks and not consumed:
                # Keep kperf/stack/trace-header events only; drop unrequested high-rate classes.
                if cls in (0x07, 0x1F, 0x25) or not has_any_tracker:
                    keep.extend(block[offset : offset + rec_size])
            offset += rec_size
        return bytes(keep)


def _sanitize_iokit_dict(raw: Any) -> dict[str, Any]:
    """Extract only GPU/display hardware properties from `.ktrace` IOKit chunk `0x8008`."""
    summary: dict[str, Any] = {"matchedServices": []}
    if not isinstance(raw, dict):
        return summary

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 6 or len(summary["matchedServices"]) >= 16:
            return
        if isinstance(node, dict):
            name = str(node.get("IOObjectClass") or node.get("IOName") or node.get("name") or "")
            if any(tok in name for tok in ("AGXAccelerator", "IOMobileFramebuffer", "IOAccelerator", "AppleCLPC")):
                entry: dict[str, Any] = {"service": name}
                for key in (
                    "model",
                    "gpu-core-count",
                    "metal-plugin-name",
                    "IOClass",
                    "width",
                    "height",
                    "refreshRate",
                ):
                    if key in node and isinstance(node[key], (int, float, str, bool)):
                        entry[key] = node[key]
                summary["matchedServices"].append(entry)
            for k, v in node.items():
                if isinstance(k, str) and any(
                    tok in k for tok in ("AGXAccelerator", "IOMobileFramebuffer", "AppleCLPC")
                ):
                    if isinstance(v, dict):
                        entry = {"service": k}
                        for sub_k, sub_v in v.items():
                            if isinstance(sub_v, (int, float, str, bool)) and len(entry) < 12:
                                entry[str(sub_k)] = sub_v
                        summary["matchedServices"].append(entry)
                elif isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(node, list):
            for item in node[:64]:
                walk(item, depth + 1)

    walk(raw)
    return summary


def parse_ktrace_v3(blob: bytes) -> dict[str, Any]:
    """Walk `.ktrace` v3 (`0x55aa0300`) TLV chunks and extract sanitized hardware/telemetry metadata.

    Never fabricates CLPC milliwatt rails when periodic CLPC chunks are absent.
    """
    if len(blob) < KTRACE_CHUNK_HEADER.size:
        raise ValueError("ktrace 数据过短，无法读取文件头")
    magic, _, _ = KTRACE_CHUNK_HEADER.unpack_from(blob, 0)
    if magic != KTRACE_MAGIC_V3:
        raise ValueError(f"非预期的 ktrace magic: {magic:#x}（预期 {KTRACE_MAGIC_V3:#x}）")

    chunks: list[dict[str, Any]] = []
    machine: dict[str, Any] = {}
    timebase: dict[str, Any] = {}
    iokit: dict[str, Any] = {}
    has_stackshot = False
    clpc_samples: list[dict[str, Any]] = []

    offset = 0
    total = len(blob)
    while offset + KTRACE_CHUNK_HEADER.size <= total and len(chunks) < 256:
        tag, subtag, size = KTRACE_CHUNK_HEADER.unpack_from(blob, offset)
        payload_start = offset + KTRACE_CHUNK_HEADER.size
        payload_end = payload_start + size
        if payload_end > total:
            chunks.append({"tag": hex(tag), "subtag": hex(subtag), "size": size, "truncated": True})
            break
        payload = blob[payload_start:payload_end]
        chunks.append({"tag": hex(tag), "subtag": hex(subtag), "size": size})

        if tag == KTRACE_TAG_TIMEBASE and len(payload) >= 32:
            # Observed iOS 26.0.1 0x8013 timebase layout: continuous/abs/numer/denom/wall.
            t0, t1, numer, denom = struct.unpack_from("<QQII", payload, 0)
            timebase = {
                "timestamp0": t0,
                "timestamp1": t1,
                "numer": numer,
                "denom": denom,
                "rawBytes": len(payload),
            }
        elif tag == KTRACE_TAG_MACHINE and payload.startswith(b"bplist"):
            try:
                parsed = plistlib.loads(payload)
                if isinstance(parsed, dict):
                    for key in (
                        "hw_model",
                        "hw_machine",
                        "os_version",
                        "os_build",
                        "cpu_count",
                        "active_cpu_count",
                        "memory_size",
                        "kernel_version",
                        "arch",
                    ):
                        if key in parsed and isinstance(parsed[key], (int, float, str, bool)):
                            machine[key] = parsed[key]
                    if not machine:
                        # Preserve safe scalar summary keys only.
                        for k, v in parsed.items():
                            if isinstance(v, (int, float, str, bool)) and len(machine) < 16:
                                machine[str(k)] = v
            except Exception:
                pass
        elif tag == KTRACE_TAG_IOKIT and payload.startswith(b"bplist"):
            try:
                iokit = _sanitize_iokit_dict(plistlib.loads(payload))
            except Exception:
                pass
        elif tag == KTRACE_TAG_STACKSHOT:
            has_stackshot = True
        elif payload.startswith(b"bplist"):
            # Inspect optional periodic system metrics / CLPC power rail bplist chunks if present.
            try:
                parsed = plistlib.loads(payload)
                if isinstance(parsed, dict) and any(
                    k in parsed
                    for k in ("packageMilliWatts", "cpuMilliWatts", "gpuMilliWatts", "aneMilliWatts", "dramMilliWatts")
                ):
                    row = {
                        k: parsed[k]
                        for k in (
                            "packageMilliWatts",
                            "cpuMilliWatts",
                            "gpuMilliWatts",
                            "aneMilliWatts",
                            "dramMilliWatts",
                            "tcmbCelsius",
                        )
                        if isinstance(parsed.get(k), (int, float))
                    }
                    if row:
                        clpc_samples.append(row)
            except Exception:
                pass

        aligned = (size + 7) & ~7
        offset = payload_start + aligned

    return {
        "format": "ktrace-v3",
        "magic": hex(magic),
        "bytesParsed": min(offset, total),
        "totalBytes": total,
        "chunkCount": len(chunks),
        "chunks": chunks[:32],
        "hasStackshot": has_stackshot,
        "timebase": timebase,
        "machine": machine,
        "iokit": iokit,
        "clpcPowerRailsPresent": bool(clpc_samples),
        "clpcSamples": clpc_samples,
    }


async def collect_raw_ktrace(
    dvt: Any,
    filters: Optional[set[int]] = None,
    *,
    duration: float = 0.8,
    max_bytes: int = 8 * 1024 * 1024,
) -> dict[str, Any]:
    """Capture a bounded `.ktrace` v3 (`curkt=True`) header+metadata snapshot over CoreProfileSessionTap."""
    from pymobiledevice3.services.dvt.instruments.core_profile_session_tap import CoreProfileSessionTap

    kdf2 = sorted(filters or {THERMAL_FILTER, 0x31CA0000})
    config: dict[str, Any] = {
        "bm": 0,
        "rp": 100,
        "ur": 200,
        "curkt": True,
        "tc": [
            {
                "tk": 3,
                "kdf2": kdf2,
                "ta": [[0], [2]],
                "uuid": str(uuid.uuid4()),
            }
        ],
    }

    tap = CoreProfileSessionTap(dvt, {}, set())
    tap._config = config
    ktrace_buf = bytearray()
    messages_seen = 0
    async with tap:
        deadline = asyncio.get_running_loop().time() + max(0.3, float(duration))
        while asyncio.get_running_loop().time() < deadline and len(ktrace_buf) < max_bytes:
            rem = max(0.05, deadline - asyncio.get_running_loop().time())
            try:
                msg = await asyncio.wait_for(tap._next_message(), timeout=rem)
            except asyncio.TimeoutError:
                break
            messages_seen += 1
            if not isinstance(msg, (bytes, bytearray)):
                continue
            if msg.startswith(b"bplist"):
                continue
            if not ktrace_buf:
                if len(msg) >= 4 and struct.unpack_from("<I", msg, 0)[0] == KTRACE_MAGIC_V3:
                    ktrace_buf.extend(msg[:max_bytes])
            else:
                remaining = max_bytes - len(ktrace_buf)
                ktrace_buf.extend(msg[:remaining])
                # Once we have the initial metadata chunk(s), stop early so we stay lightweight.
                if len(ktrace_buf) >= 256 * 1024:
                    break

    if not ktrace_buf:
        return {
            "format": "ktrace-v3",
            "captured": False,
            "messagesSeen": messages_seen,
            "clpcPowerRailsPresent": False,
        }
    parsed = parse_ktrace_v3(bytes(ktrace_buf))
    parsed["captured"] = True
    parsed["messagesSeen"] = messages_seen
    return parsed
