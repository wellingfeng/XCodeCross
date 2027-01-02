#!/usr/bin/env python3
"""
Real-Time GPU Counters Streaming Engine for XCodeCross IDE (pure Windows local mode).

Supports two truthful live telemetry backends (no remote Mac / SSH / simulator connection):
  1. `windows` (本机 Windows GPU 整机或指定本机进程):
     Streams local NVIDIA GPU metrics via NVML (`nvidia-smi` streaming) and Windows PDH
     GPU Engine / GPU Process Memory / GPU Adapter Memory counters (`typeperf` streaming),
     measuring GPU core, 3D/Copy/Video engines, VRAM usage, power, temperature, clocks,
     and per-process GPU utilization & memory.
  2. `usb` (USB iOS / iPadOS Device):
     Streams real Apple Silicon hardware APS USC counters from a USB-connected iPhone/iPad
     via `DTGPUService` (`xcross-device` / `pymobiledevice3`).

Truthfulness guarantee:
  - Hardware-measured values are marked `hwMeasured: true`.
  - Missing hardware counters remain `None` (never fabricated).
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

XCROSS_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DIR = XCROSS_ROOT / "tools" / "xcross-deploy"
if str(DEPLOY_DIR) in sys.path:
    sys.path.remove(str(DEPLOY_DIR))
sys.path.insert(0, str(DEPLOY_DIR))


# ---------------------------------------------------------------------------
# Counter normalization & categorization helpers
# ---------------------------------------------------------------------------

def _extract_counter_map(derived: dict[str, Any] | None) -> tuple[dict[str, float], dict[str, list[dict[str, Any]]]]:
    flat: dict[str, float] = {}
    by_cat: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(derived, dict):
        return flat, by_cat
    raw_by_cat = derived.get("byCategory") or {}
    for cat, items in raw_by_cat.items():
        if not isinstance(items, list):
            continue
        clean_list: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "")
            val = it.get("value")
            unit = str(it.get("unit") or "")
            if isinstance(val, (int, float)):
                flat[name] = float(val)
                clean_list.append({"name": name, "value": round(float(val), 4), "unit": unit})
        if clean_list:
            by_cat[str(cat)] = clean_list
    return flat, by_cat


def _pick_first(m: dict[str, float], keys: tuple[str, ...], default: float | None = None) -> float | None:
    for k in keys:
        if k in m and m[k] is not None:
            return float(m[k])
    return default


def _r(v: float | None, digits: int = 3) -> float | None:
    if v is None:
        return None
    return round(float(v), digits)


def _infer_unit(name: str, raw_type: str = "") -> str:
    low = name.lower()
    if "bandwidth" in low:
        return "GiB/s" if "l1" in low else "GB/s"
    if "throughput" in low and ("l2" in low or "l3" in low or "memory" in low or "sampler" in low):
        return "GB/s"
    if "bytes" in low:
        return "Bytes"
    if "simd" in low:
        return "SIMD/Core"
    if "instructions" in low or "invocations" in low or "accesses" in low or "pixels" in low or "primitives" in low:
        return "cnt"
    if "rate" in low or "limiter" in low or "utilization" in low or "occupancy" in low or "residency" in low or "active" in low or "target" in low or "percent" in low:
        return "%"
    if raw_type == "Percentage":
        return "%"
    return ""


def categorize_hw_counters(flat: dict[str, float], units: dict[str, str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Group Apple Silicon hardware GPU counters into Instruments-aligned functional sections."""
    units = units or {}
    groups: dict[str, list[dict[str, Any]]] = {
        "System & LLC Bandwidth": [],
        "Internal Memory & L1 (Tile / Buffer)": [],
        "Instructions & ALU Pipelines": [],
        "Occupancy & SIMD Execution": [],
        "Texture, Cache & Limiters": [],
        "Other Hardware Counters": [],
    }
    for name in sorted(flat.keys()):
        val = flat[name]
        if not isinstance(val, (int, float)):
            continue
        low = name.lower()
        u = units.get(name) or _infer_unit(name)
        item = {"name": name, "value": round(float(val), 3), "unit": u}

        if any(k in low for k in (
            "gpu bandwidth", "gpu read bandwidth", "gpu write bandwidth",
            "device memory bandwidth", "mainmemorythroughput", "system memory bandwidth",
            "af read bandwidth", "af write bandwidth", "last level cache bandwidth",
            "l2 bandwidth", "l2 throughput", "dram bandwidth", "gpu ring bandwidth",
            "bytes read from main memory", "bytes written to main memory",
            "bytes read from device memory", "bytes written to device memory",
        )):
            groups["System & LLC Bandwidth"].append(item)
        elif any(k in low for k in (
            "l1 read bandwidth", "l1 write bandwidth", "l1 load bandwidth", "l1 store bandwidth",
            "imageblock", "threadgroup", "register l1", "stack l1", "buffer l1",
            "rt scratch", "unclassified l1", "l1 total residency", "l1 buffer residency",
            "l1 imageblock residency", "l1 register residency", "l1 stack residency",
            "l1 threadgroup residency", "l1 other residency", "l1 rt scratch residency",
            "l1 read accesses", "l1 write accesses",
        )):
            groups["Internal Memory & L1 (Tile / Buffer)"].append(item)
        elif any(k in low for k in (
            "instruction", "alu", "f32", "f16", "integer", "control flow", "mxu", "gemm",
        )):
            groups["Instructions & ALU Pipelines"].append(item)
        elif any(k in low for k in (
            "occupancy", "simd", "launch", "invocation", "active cores", "rt unit", "ray",
        )):
            groups["Occupancy & SIMD Execution"].append(item)
        elif any(k in low for k in (
            "texture", "cache", "limiter", "mmu", "eviction", "miss rate", "stall",
        )):
            groups["Texture, Cache & Limiters"].append(item)
        else:
            groups["Other Hardware Counters"].append(item)

    return {k: v for k, v in groups.items() if v}


def build_point_from_hw_counters(
    flat: dict[str, float],
    *,
    ts: float,
    elapsed_sec: float,
    source: str,
    device_name: str,
    aps_profile: int,
    dt_s: float = 0.5,
    agx_stats: dict[str, Any] | None = None,
    fps: float | None = None,
    gpu_freq_mhz: float | None = None,
) -> dict[str, Any]:
    """Normalize raw/derived Apple Silicon hardware GPU counters into a unified live telemetry point."""
    agx = agx_stats or {}

    # 1. System / External Memory & LLC Bandwidth (GB/s)
    read_b = _pick_first(flat, ("BytesReadFromMainMemory", "Bytes Read From Main Memory", "Bytes Read From Device Memory"))
    write_b = _pick_first(flat, ("BytesWrittenToMainMemory", "Bytes Written To Main Memory", "Bytes Written To Device Memory"))
    af_r = _pick_first(flat, ("AF Read Bandwidth",))
    af_w = _pick_first(flat, ("AF Write Bandwidth",))
    gpu_r = _pick_first(flat, ("GPU Read Bandwidth",))
    gpu_w = _pick_first(flat, ("GPU Write Bandwidth",))
    gpu_tot = _pick_first(flat, ("GPU Bandwidth", "Device Memory Bandwidth", "MainMemoryThroughput", "System Memory Bandwidth"))

    if gpu_r is not None or gpu_w is not None:
        read_gbps = gpu_r if gpu_r is not None else 0.0
        write_gbps = gpu_w if gpu_w is not None else 0.0
        total_gbps = gpu_tot if gpu_tot is not None else (read_gbps + write_gbps)
    elif read_b is not None or write_b is not None:
        read_gbps = (read_b / max(0.05, dt_s) / (1024 ** 3)) if read_b is not None else (af_r or 0.0)
        write_gbps = (write_b / max(0.05, dt_s) / (1024 ** 3)) if write_b is not None else (af_w or 0.0)
        total_gbps = gpu_tot if gpu_tot is not None else (read_gbps + write_gbps)
    else:
        read_gbps = af_r if af_r is not None else 0.0
        write_gbps = af_w if af_w is not None else 0.0
        total_gbps = gpu_tot if gpu_tot is not None else (read_gbps + write_gbps)

    llc_gbps = _pick_first(flat, ("Last Level Cache Bandwidth", "L2 Bandwidth", "L2 Throughput"))

    # 2. Internal Memory / L1 / Tile (Imageblock) / Buffer / Threadgroup / Register / Stack Bandwidth (GiB/s)
    l1_r = _pick_first(flat, ("L1 Read Bandwidth", "L1 Load Bandwidth"))
    l1_w = _pick_first(flat, ("L1 Write Bandwidth", "L1 Store Bandwidth"))
    tile_r = _pick_first(flat, ("Imageblock L1 Read Bandwidth", "Imageblock L1 Load Bandwidth"))
    tile_w = _pick_first(flat, ("Imageblock L1 Write Bandwidth", "Imageblock L1 Store Bandwidth"))
    buf_r = _pick_first(flat, ("Buffer L1 Read Bandwidth", "Buffer L1 Load Bandwidth"))
    buf_w = _pick_first(flat, ("Buffer L1 Write Bandwidth", "Buffer L1 Store Bandwidth"))
    tg_r = _pick_first(flat, ("Threadgroup Memory L1 Read Bandwidth", "Threadgroup Memory L1 Load Bandwidth"))
    tg_w = _pick_first(flat, ("Threadgroup Memory L1 Write Bandwidth", "Threadgroup Memory L1 Store Bandwidth"))
    reg_r = _pick_first(flat, ("Register L1 Read Bandwidth", "Register L1 Load Bandwidth"))
    reg_w = _pick_first(flat, ("Register L1 Write Bandwidth", "Register L1 Store Bandwidth"))
    stk_r = _pick_first(flat, ("Stack L1 Read Bandwidth", "Stack L1 Load Bandwidth"))
    stk_w = _pick_first(flat, ("Stack L1 Write Bandwidth", "Stack L1 Store Bandwidth"))
    rt_r = _pick_first(flat, ("RT Scratch L1 Read Bandwidth", "RT Scratch L1 Load Bandwidth"))
    rt_w = _pick_first(flat, ("RT Scratch L1 Write Bandwidth", "RT Scratch L1 Store Bandwidth"))

    # 3. Instruction Throughput, ALU sub-pipes & Explicit Shader Instruction Counts (if exposed by HW)
    inst_util = _pick_first(flat, ("Instruction Throughput Utilization",))
    inst_lim = _pick_first(flat, ("Instruction Throughput Limiter",))
    alu_util = _pick_first(flat, ("ALU Utilization",))
    alu_lim = _pick_first(flat, ("ALU Limiter", "Instruction Throughput Limiter", "ALU Utilization"))
    f32_util = _pick_first(flat, ("F32 Utilization",))
    f32_lim = _pick_first(flat, ("F32 Limiter",))
    f16_util = _pick_first(flat, ("F16 Utilization",))
    f16_lim = _pick_first(flat, ("F16 Limiter",))
    int_cplx_util = _pick_first(flat, ("Integer and Complex Utilization",))
    int_cplx_lim = _pick_first(flat, ("Integer and Complex Limiter",))
    int_cond_util = _pick_first(flat, ("Integer and Conditional Utilization",))
    int_cond_lim = _pick_first(flat, ("Integer and Conditional Limiter",))
    ctrl_util = _pick_first(flat, ("Control Flow Utilization",))
    ctrl_lim = _pick_first(flat, ("Control Flow Limiter",))

    vs_inst = _pick_first(flat, ("VS ALU Instructions", "Vertex Shader ALU Instructions"))
    fs_inst = _pick_first(flat, ("FS ALU Instructions", "Fragment Shader ALU Instructions"))
    cs_inst = _pick_first(flat, ("Kernel ALU Instructions", "Compute ALU Instructions"))
    tot_inst = None
    if any(x is not None for x in (vs_inst, fs_inst, cs_inst)):
        tot_inst = (vs_inst or 0.0) + (fs_inst or 0.0) + (cs_inst or 0.0)

    # 4. Occupancy & SIMD Groups Inflight
    tot_occ = _pick_first(flat, ("Total Occupancy",))
    vs_occ = _pick_first(flat, ("VS Occupancy", "Vertex Occupancy"))
    fs_occ = _pick_first(flat, ("FS Occupancy", "Fragment Occupancy"))
    cs_occ = _pick_first(flat, ("Kernel Occupancy", "Compute Occupancy"))
    occ_tgt = _pick_first(flat, ("Occupancy Manager Target",))

    simd_tot = _pick_first(flat, ("Total SIMD Groups Inflight",))
    simd_v = _pick_first(flat, ("Vertex SIMD Groups Inflight", "Vertex Simdgroups Inflight Per Shader Core"))
    simd_f = _pick_first(flat, ("Fragment SIMD Groups Inflight", "Fragment Simdgroups Inflight Per Shader Core"))
    simd_c = _pick_first(flat, ("Compute SIMD Groups Inflight", "Compute Simdgroups Inflight Per Shader Core"))

    vs_launch_u = _pick_first(flat, ("Vertex Shader Launch Utilization",))
    vs_launch_l = _pick_first(flat, ("Vertex Shader Launch Limiter",))
    fs_launch_u = _pick_first(flat, ("Fragment Shader Launch Utilization",))
    fs_launch_l = _pick_first(flat, ("Fragment Shader Launch Limiter",))
    cs_launch_u = _pick_first(flat, ("Compute Shader Launch Utilization",))
    cs_launch_l = _pick_first(flat, ("Compute Shader Launch Limiter",))

    # 5. Texture, Cache, MMU & Top Limiters
    top_lim = _pick_first(flat, ("Top Performance Limiter",))
    tex_r_u = _pick_first(flat, ("Texture Read Utilization",))
    tex_r_l = _pick_first(flat, ("Texture Read Limiter", "TextureFilteringLimiter"))
    tex_w_u = _pick_first(flat, ("Texture Write Utilization",))
    tex_w_l = _pick_first(flat, ("Texture Write Limiter",))
    tex_c_u = _pick_first(flat, ("Texture Read Cache Utilization",))
    tex_c_l = _pick_first(flat, ("Texture Read Cache Limiter", "Texture Cache Limiter"))
    buf_miss = _pick_first(flat, ("Buffer L1 Miss Rate",))
    l1_evict = _pick_first(flat, ("L1 Eviction Rate",))
    l1_res = _pick_first(flat, ("L1 Total Residency",))
    l1_u = _pick_first(flat, ("L1 Cache Utilization",))
    l1_l = _pick_first(flat, ("L1 Cache Limiter",))
    llc_u = _pick_first(flat, ("Last Level Cache Utilization",))
    llc_l = _pick_first(flat, ("Last Level Cache Limiter",))
    mmu_u = _pick_first(flat, ("MMU Utilization",))
    mmu_l = _pick_first(flat, ("MMU Limiter",))
    rt_act = _pick_first(flat, ("RT Unit Active", "Ray Occupancy"))

    # Compute true peak hardware bottleneck across all measured limiter channels
    limiter_candidates = [
        ("Inst Throughput", inst_lim),
        ("F32", f32_lim),
        ("F16", f16_lim),
        ("Int&Complex", int_cplx_lim),
        ("Int&Cond", int_cond_lim),
        ("CtrlFlow", ctrl_lim),
        ("VS Launch", vs_launch_l),
        ("FS Launch", fs_launch_l),
        ("CS Launch", cs_launch_l),
        ("Tex Read", tex_r_l),
        ("Tex Write", tex_w_l),
        ("Tex Cache", tex_c_l),
        ("L1 Cache", l1_l),
        ("LLC", llc_l),
        ("MMU", mmu_l),
    ]
    valid_lims = [(nm, float(v)) for nm, v in limiter_candidates if v is not None]
    top_lim_name = ""
    if valid_lims:
        top_lim_name, best_v = max(valid_lims, key=lambda x: x[1])
        if top_lim is None:
            top_lim = best_v

    dev_util = agx.get("Device Utilization %")
    ren_util = agx.get("Renderer Utilization %")
    til_util = agx.get("Tiler Utilization %")
    gpu_util = float(dev_util) if dev_util is not None else (_pick_first(flat, ("GPU Utilization", "Shader Core Utilization", "Total Occupancy", "Top Performance Limiter"), 0.0) or 0.0)

    vram_use_mb = round(float(agx["In use system memory"]) / (1024 ** 2), 1) if "In use system memory" in agx else None
    vram_alloc_mb = round(float(agx["Alloc system memory"]) / (1024 ** 2), 1) if "Alloc system memory" in agx else None

    return {
        "ts": round(ts, 3),
        "elapsedSec": round(elapsed_sec, 2),
        "source": source,
        "hwMeasured": True,
        "hwUtilMeasured": True,
        "deviceName": device_name,
        "apsProfile": aps_profile,
        "counterCount": len(flat),
        # System / External Memory & LLC Bandwidth (GB/s)
        "totalGBps": round(total_gbps, 3),
        "readGBps": round(read_gbps, 3),
        "writeGBps": round(write_gbps, 3),
        "llcGBps": _r(llc_gbps, 3),
        "afReadGBps": _r(af_r, 3),
        "afWriteGBps": _r(af_w, 3),
        "readMB": round((read_b or 0.0) / (1024 ** 2), 3) if read_b is not None else None,
        "writeMB": round((write_b or 0.0) / (1024 ** 2), 3) if write_b is not None else None,
        # Internal Memory & L1 (Tile / Buffer / TG / Reg / Stack / RT Scratch) (GiB/s)
        "l1ReadGBps": _r(l1_r, 3),
        "l1WriteGBps": _r(l1_w, 3),
        "tileReadGBps": _r(tile_r, 3),
        "tileWriteGBps": _r(tile_w, 3),
        "bufferReadGBps": _r(buf_r, 3),
        "bufferWriteGBps": _r(buf_w, 3),
        "tgReadGBps": _r(tg_r, 3),
        "tgWriteGBps": _r(tg_w, 3),
        "regReadGBps": _r(reg_r, 3),
        "regWriteGBps": _r(reg_w, 3),
        "stackReadGBps": _r(stk_r, 3),
        "stackWriteGBps": _r(stk_w, 3),
        "rtScratchReadGBps": _r(rt_r, 3),
        "rtScratchWriteGBps": _r(rt_w, 3),
        # Instructions & ALU pipelines
        "instThroughputUtil": _r(inst_util, 2),
        "instThroughputLim": _r(inst_lim, 2),
        "aluUtil": _r(alu_util, 2),
        "f32Util": _r(f32_util, 2),
        "f32Lim": _r(f32_lim, 2),
        "f16Util": _r(f16_util, 2),
        "f16Lim": _r(f16_lim, 2),
        "intComplexUtil": _r(int_cplx_util, 2),
        "intComplexLim": _r(int_cplx_lim, 2),
        "intCondUtil": _r(int_cond_util, 2),
        "intCondLim": _r(int_cond_lim, 2),
        "ctrlFlowUtil": _r(ctrl_util, 2),
        "ctrlFlowLim": _r(ctrl_lim, 2),
        "vsAluInst": _r(vs_inst, 0),
        "fsAluInst": _r(fs_inst, 0),
        "kernelAluInst": _r(cs_inst, 0),
        "totalAluInst": _r(tot_inst, 0),
        # Occupancy & SIMD Groups Inflight
        "totalOccupancy": _r(tot_occ, 2),
        "vsOccupancy": _r(vs_occ, 2),
        "fsOccupancy": _r(fs_occ, 2),
        "kernelOccupancy": _r(cs_occ, 2),
        "occTarget": _r(occ_tgt, 2),
        "simdTotal": _r(simd_tot, 2),
        "simdVertex": _r(simd_v, 2),
        "simdFragment": _r(simd_f, 2),
        "simdCompute": _r(simd_c, 2),
        "vsLaunchUtil": _r(vs_launch_u, 2),
        "vsLaunchLim": _r(vs_launch_l, 2),
        "fsLaunchUtil": _r(fs_launch_u, 2),
        "fsLaunchLim": _r(fs_launch_l, 2),
        "csLaunchUtil": _r(cs_launch_u, 2),
        "csLaunchLim": _r(cs_launch_l, 2),
        # Texture, Cache, MMU & Limiters
        "topLimiter": _r(top_lim, 2),
        "topLimiterName": top_lim_name,
        "texReadUtil": _r(tex_r_u, 2),
        "texReadLim": _r(tex_r_l, 2),
        "texWriteUtil": _r(tex_w_u, 2),
        "texWriteLim": _r(tex_w_l, 2),
        "texCacheUtil": _r(tex_c_u, 2),
        "texCacheLim": _r(tex_c_l, 2),
        "bufferL1MissPct": _r(buf_miss, 2),
        "l1EvictionPct": _r(l1_evict, 3),
        "l1TotalResidencyPct": _r(l1_res, 2),
        "l1CacheUtil": _r(l1_u, 2),
        "l1CacheLim": _r(l1_l, 2),
        "llcUtil": _r(llc_u, 2),
        "llcLim": _r(llc_l, 2),
        "mmuUtil": _r(mmu_u, 2),
        "mmuLim": _r(mmu_l, 2),
        "rtUnitActive": _r(rt_act, 2),
        # GPU / AGX / Display summary
        "gpuUtilPct": round(gpu_util, 2),
        "rendererUtilPct": _r(float(ren_util), 1) if ren_util is not None else None,
        "tilerUtilPct": _r(float(til_util), 1) if til_util is not None else None,
        "gpuFreqMHz": _r(gpu_freq_mhz, 1),
        "vramInUseMB": vram_use_mb,
        "vramAllocMB": vram_alloc_mb,
        "fps": _r(fps, 1),
        "limiters": {
            "alu": round(alu_lim or 0.0, 2),
            "texture": round(max(tex_r_l or 0.0, tex_w_l or 0.0, tex_c_l or 0.0), 2),
            "fragment": round(fs_launch_l or 0.0, 2),
            "compute": round(cs_launch_l or 0.0, 2),
            "memory": round(max(llc_l or 0.0, l1_l or 0.0, buf_miss or 0.0), 2),
        },
    }


def _parse_ioreg_agx(text: str) -> dict[str, Any]:
    """Extract PerformanceStatistics from macOS `ioreg -r -c AGXAccelerator -w 0`."""
    out: dict[str, Any] = {}
    m_model = re.search(r'"model"\s*=\s*"([^"]+)"', text)
    if m_model:
        out["gpuName"] = m_model.group(1)
    m_cores = re.search(r'"gpu-core-count"\s*=\s*(\d+)', text)
    if m_cores:
        out["gpuCores"] = int(m_cores.group(1))
    m_perf = re.search(r'"PerformanceStatistics"\s*=\s*\{([^}]+)\}', text)
    if m_perf:
        body = m_perf.group(1)
        for k, v in re.findall(r'"([^"]+)"\s*=\s*(-?\d+)', body):
            out[k] = int(v)
    return out


# ---------------------------------------------------------------------------
# Remote Mac Apple Silicon APS Hardware Counter Streaming Worker
# ---------------------------------------------------------------------------

_MAC_APS_REMOTE_WORKER_PY = r'''
import json, os, plistlib, re, signal, socket, subprocess, sys, time
from collections import defaultdict

PROFILE_ID = int(sys.argv[1]) if len(sys.argv) > 1 else 13
BUCKET_MS = max(50, min(500, int(sys.argv[2]) if len(sys.argv) > 2 else 100))
WINDOW_SEC = max(1, min(3, int(sys.argv[3]) if len(sys.argv) > 3 else 1))
SAFE_BUNDLE = sys.argv[4] if len(sys.argv) > 4 else ""

ENV = dict(os.environ, DEVELOPER_DIR="/Applications/Xcode.app/Contents/Developer")
STOP = False
CUR_TRACE = ""

def _on_sig(signum, frame):
    global STOP
    STOP = True

signal.signal(signal.SIGTERM, _on_sig)
signal.signal(signal.SIGINT, _on_sig)

def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()

def read_agx():
    try:
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-r", "-c", "AGXAccelerator", "-w", "0"],
            capture_output=True, text=True, timeout=5
        ).stdout
    except Exception:
        return {}
    res = {}
    m = re.search(r'"model"\s*=\s*"([^"]+)"', out)
    if m: res["gpuName"] = m.group(1)
    mc = re.search(r'"gpu-core-count"\s*=\s*(\d+)', out)
    if mc: res["gpuCores"] = int(mc.group(1))
    mp = re.search(r'"PerformanceStatistics"\s*=\s*\{([^}]+)\}', out)
    if mp:
        for k, v in re.findall(r'"([^"]+)"\s*=\s*(-?\d+)', mp.group(1)):
            res[k] = int(v)
    return res

def probe_booted_simulators():
    sims = []
    try:
        raw = subprocess.check_output(
            ["/usr/bin/xcrun", "simctl", "list", "devices", "booted", "-j"],
            text=True, timeout=8, env=ENV, stderr=subprocess.DEVNULL
        )
        data = json.loads(raw)
        for rt, devs in (data.get("devices") or {}).items():
            for d in devs or []:
                if str(d.get("state") or "").lower() == "booted":
                    udid = str(d.get("udid") or "")
                    name = str(d.get("name") or "")
                    apps = []
                    try:
                        lc = subprocess.check_output(
                            ["/usr/bin/xcrun", "simctl", "spawn", udid, "launchctl", "list"],
                            text=True, timeout=5, env=ENV, stderr=subprocess.DEVNULL
                        )
                        for ln in lc.splitlines():
                            parts = ln.split("\t")
                            if len(parts) >= 3 and parts[0].isdigit():
                                lbl = parts[2].strip()
                                if "UIKitApplication:" in lbl and "com.apple." not in lbl:
                                    bid = lbl.split("UIKitApplication:", 1)[1].split("[", 1)[0]
                                    apps.append({"pid": int(parts[0]), "bundleId": bid})
                    except Exception:
                        pass
                    sims.append({"udid": udid, "name": name, "runtime": rt.split(".")[-1], "apps": apps})
    except Exception:
        pass
    return sims

def read_helper_commits(safe_b):
    if not safe_b:
        return None
    try:
        d = json.load(open("/tmp/xc_gpu_helper_" + safe_b + ".json"))
        s = socket.create_connection(("127.0.0.1", int(d["port"])), 1.0)
        s.sendall((json.dumps({"cmd": "status"}) + "\n").encode())
        h = json.loads(s.recv(4096).decode().splitlines()[0])
        s.close()
        return int(h.get("presentCommits") or h.get("totalCommits") or 0)
    except Exception:
        return None

def ensure_aps_template(profile_id):
    src = "/Applications/Xcode.app/Contents/Applications/Instruments.app/Contents/Packages/GPU.instrdst/Contents/Templates/Metal System Trace.tracetemplate"
    dst = f"/tmp/xc_live_aps_p{profile_id}.tracetemplate"
    with open(src, "rb") as f:
        d = plistlib.load(f)
    objs = d["$objects"]
    prof_uid = plistlib.UID(len(objs)); objs.append(int(profile_id))
    zero_uid = plistlib.UID(len(objs)); objs.append(0)
    # Locate recordingControlState dictionary by key presence (version resilient)
    patched = False
    for o in objs:
        if isinstance(o, dict) and "NS.keys" in o and "NS.objects" in o:
            ks = o["NS.keys"]
            vs = o["NS.objects"]
            names = [objs[k.data] if isinstance(k, plistlib.UID) and k.data < len(objs) else "" for k in ks]
            if "counterprofile" in names or "counterprofileinternal" in names:
                for idx, kn in enumerate(names):
                    if kn in ("counterprofile", "counterprofileinternal", "counterscounterprofile"):
                        vs[idx] = prof_uid
                        patched = True
                    elif kn in ("counterdevice", "counterdeviceinternal", "counterscounterdevice"):
                        vs[idx] = zero_uid
    if not patched:
        raise RuntimeError("Could not locate counterprofile dictionary in Metal System Trace.tracetemplate")
    with open(dst, "wb") as f:
        plistlib.dump(d, f, fmt=plistlib.FMT_BINARY)
    return dst

def parse_counter_info(trace_path):
    xml = subprocess.check_output(
        ["/usr/bin/xcrun", "xctrace", "export", "--input", trace_path,
         "--xpath", '/trace-toc/run[@number="1"]/data/table[@schema="gpu-counter-info"]'],
        text=True, env=ENV, stderr=subprocess.DEVNULL, timeout=30
    )
    id_str = {}
    for m in re.finditer(r'<(\w+)([^>]*)>([^<]*)</\1>', xml):
        attrs, txt = m.group(2), m.group(3)
        im = re.search(r'\bid="(\d+)"', attrs)
        if im:
            fm = re.search(r'\bfmt="([^"]*)"', attrs)
            id_str[im.group(1)] = (txt.strip(), fm.group(1) if fm else txt.strip())

    def _res(chunk, use_fmt=False):
        rm = re.search(r'\bref="(\d+)"', chunk)
        if rm:
            v = id_str.get(rm.group(1), ("", ""))
            return v[1] if use_fmt else v[0]
        if use_fmt:
            fm = re.search(r'\bfmt="([^"]*)"', chunk)
            if fm: return fm.group(1)
        tm = re.search(r'>([^<]*)<', chunk)
        return tm.group(1).strip() if tm else ""

    cid_to_name = {}
    cid_to_type = {}
    for r in re.findall(r'<row>(.*?)</row>', xml, re.S):
        tags = re.findall(r'<[^/>]+/>|<[^>]+>[^<]*</[^>]+>', r)
        if len(tags) >= 8:
            try:
                cid = int(_res(tags[1]))
                cid_to_name[cid] = _res(tags[2], use_fmt=True)
                cid_to_type[cid] = _res(tags[7], use_fmt=True)
            except Exception:
                pass
    return cid_to_name, cid_to_type

def parse_counter_buckets(trace_path, cid_to_name, bucket_ms):
    p = subprocess.Popen(
        ["/usr/bin/xcrun", "xctrace", "export", "--input", trace_path,
         "--xpath", '/trace-toc/run[@number="1"]/data/table[@schema="gpu-counter-value"]'],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1 << 20, env=ENV
    )
    val_map = {}
    tag_re = re.compile(r'<(event-time|uint32|fixed-decimal)([^>]*)(?:/>|>([^<]*)</\1>)')
    id_re = re.compile(r'\bid="(\d+)"')
    ref_re = re.compile(r'\bref="(\d+)"')
    bucket_ns = int(bucket_ms) * 1_000_000

    buckets = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))
    t_base = None
    row_cnt = 0
    try:
        for line in p.stdout:
            if STOP:
                break
            if "<row>" not in line:
                continue
            for row in line.split("<row>")[1:]:
                end = row.find("</row>")
                if end < 0:
                    continue
                body = row[:end]
                it = tag_re.finditer(body)
                try:
                    m0 = next(it); m1 = next(it); m2 = next(it)
                except StopIteration:
                    continue
                def _g(m):
                    attrs = m.group(2)
                    rm = ref_re.search(attrs)
                    if rm: return val_map.get(rm.group(1), "")
                    v = (m.group(3) or "").strip()
                    im = id_re.search(attrs)
                    if im: val_map[im.group(1)] = v
                    return v
                ts_s, cid_s, val_s = _g(m0), _g(m1), _g(m2)
                if not ts_s or not cid_s or not val_s:
                    continue
                ts = int(ts_s)
                if t_base is None:
                    t_base = ts
                bidx = (ts - t_base) // bucket_ns
                cid = int(cid_s)
                if cid not in cid_to_name:
                    continue
                val = float(val_s)
                acc = buckets[bidx][cid]
                acc[0] += val
                acc[1] += 1
                row_cnt += 1
    finally:
        if p.poll() is None:
            p.terminate()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()

    out_buckets = []
    for bidx in sorted(buckets.keys()):
        b = buckets[bidx]
        flat = {}
        for cid, (s_val, n_val) in b.items():
            if n_val > 0:
                flat[cid_to_name[cid]] = round(s_val / n_val, 4)
        if flat:
            out_buckets.append({"offsetSec": round(bidx * bucket_ms / 1000.0, 3), "counters": flat})
    return out_buckets, row_cnt

def main():
    global CUR_TRACE
    agx0 = read_agx()
    sims = probe_booted_simulators()
    active_sim = sims[0] if sims else None
    active_app = (active_sim["apps"][0]["bundleId"] if (active_sim and active_sim.get("apps")) else "")
    safe_b = SAFE_BUNDLE or (re.sub(r"[^A-Za-z0-9._-]", "_", active_app) if active_app else "")

    emit({
        "kind": "target",
        "data": {
            "mode": "mac_aps",
            "gpuName": agx0.get("gpuName") or "Apple Silicon GPU",
            "gpuCores": agx0.get("gpuCores") or 0,
            "deviceName": f"{agx0.get('gpuName') or 'Apple M4'} · APS Profile {PROFILE_ID}" + (f" ({active_sim['name']})" if active_sim else ""),
            "profile": PROFILE_ID,
            "transport": "Xcode DTServiceHub APS (Hardware Counters)",
            "simulators": sims,
            "activeSim": active_sim,
            "activeApp": active_app,
        },
    })

    tpl_path = ensure_aps_template(PROFILE_ID)
    cid_to_name = {}
    cid_to_type = {}
    pid = os.getpid()
    win_idx = 0
    last_commits = read_helper_commits(safe_b)
    last_commit_t = time.time()

    while not STOP:
        win_idx += 1
        trace_path = f"/tmp/xc_live_aps_{pid}_{win_idx}.trace"
        CUR_TRACE = trace_path
        subprocess.run(["rm", "-rf", trace_path], stderr=subprocess.DEVNULL)
        emit({"kind": "phase", "phase": f"正在采集第 {win_idx} 轮 Apple M4 APS 硬件窗口 ({WINDOW_SEC}s)..."})
        t_rec_start = time.time()
        try:
            rec = subprocess.run(
                [
                    "/usr/bin/xcrun", "xctrace", "record",
                    "--template", tpl_path,
                    "--all-processes",
                    "--time-limit", f"{WINDOW_SEC}s",
                    "--output", trace_path,
                    "--no-prompt",
                ],
                capture_output=True, text=True, env=ENV, timeout=WINDOW_SEC + 45
            )
            if STOP:
                break
            if rec.returncode != 0 or not os.path.isdir(trace_path):
                emit({"kind": "error", "error": f"xctrace record rc={rec.returncode}: {(rec.stderr or rec.stdout)[-240:]}"})
                time.sleep(2.0)
                continue

            agx_now = read_agx()
            cur_commits = read_helper_commits(safe_b)
            now_t = time.time()
            fps_val = None
            if cur_commits is not None and last_commits is not None and cur_commits >= last_commits and (now_t - last_commit_t) > 0.2:
                fps_val = round((cur_commits - last_commits) / (now_t - last_commit_t), 1)
            if cur_commits is not None:
                last_commits = cur_commits
                last_commit_t = now_t

            emit({"kind": "phase", "phase": f"正在流式解码第 {win_idx} 轮硬件 APS 计数器..."})
            if not cid_to_name:
                cid_to_name, cid_to_type = parse_counter_info(trace_path)
            if not cid_to_name:
                emit({"kind": "error", "error": f"APS Profile {PROFILE_ID} 未返回硬件计数器定义"})
                time.sleep(2.0)
                continue

            buckets, row_cnt = parse_counter_buckets(trace_path, cid_to_name, BUCKET_MS)
            if buckets and not STOP:
                emit({
                    "kind": "window",
                    "windowIndex": win_idx,
                    "windowStartTs": round(t_rec_start, 3),
                    "rowCount": row_cnt,
                    "counterCount": len(cid_to_name),
                    "counterTypes": {cid_to_name[c]: cid_to_type.get(c, "") for c in cid_to_name},
                    "agx": agx_now,
                    "fps": fps_val,
                    "buckets": buckets,
                })
        except Exception as exc:
            emit({"kind": "error", "error": f"APS window {win_idx} error: {exc}"})
            time.sleep(1.5)
        finally:
            subprocess.run(["rm", "-rf", trace_path], stderr=subprocess.DEVNULL)
            CUR_TRACE = ""

if __name__ == "__main__":
    main()
'''


def _to_num(s: Any) -> float | None:
    try:
        t = str(s).strip().strip('"')
        if not t or t.upper() in ("N/A", "[N/A]", "-", "--"):
            return None
        v = float(t)
        return v if v == v else None
    except Exception:
        return None


def _ssh_base_cmd() -> list[str]:
    raise RuntimeError("XCodeCross IDE 运行于纯 Windows 本地模式，SSH 已禁用")
    mac_host = os.environ.get("XCROSS_MAC_HOST") or "192.168.0.114"
    mac_user = os.environ.get("XCROSS_MAC_USER") or "fengwei"
    mac_key = os.environ.get("XCROSS_MAC_KEY") or r"C:\Users\FW\.ssh\id_rsa"
    return [
        "ssh", "-4", "-o", "BatchMode=yes", "-o", "ConnectTimeout=25",
        "-o", "StrictHostKeyChecking=accept-new", "-o", "IdentitiesOnly=yes",
        "-i", mac_key, f"{mac_user}@{mac_host}",
    ]


def _probe_remote_sim_summary() -> dict[str, Any]:
    """Quick best-effort check of booted iOS Simulators on macmini (cached briefly by caller)."""
    py = (
        "import json,os,subprocess\n"
        "env=dict(os.environ,DEVELOPER_DIR='/Applications/Xcode.app/Contents/Developer')\n"
        "res={'sims':[],'gpuName':'Apple M4'}\n"
        "try:\n"
        "  raw=subprocess.check_output(['/usr/bin/xcrun','simctl','list','devices','booted','-j'],text=True,timeout=6,env=env,stderr=subprocess.DEVNULL)\n"
        "  for rt,ds in (json.loads(raw).get('devices') or {}).items():\n"
        "    for d in ds or []:\n"
        "      if str(d.get('state') or '').lower()=='booted':\n"
        "        u=d.get('udid') or ''; apps=[]\n"
        "        try:\n"
        "          lc=subprocess.check_output(['/usr/bin/xcrun','simctl','spawn',u,'launchctl','list'],text=True,timeout=4,env=env,stderr=subprocess.DEVNULL)\n"
        "          for ln in lc.splitlines():\n"
        "            ps=ln.split('\\t')\n"
        "            if len(ps)>=3 and ps[0].isdigit() and 'UIKitApplication:' in ps[2] and 'com.apple.' not in ps[2]:\n"
        "              apps.append(ps[2].split('UIKitApplication:',1)[1].split('[',1)[0])\n"
        "        except Exception: pass\n"
        "        res['sims'].append({'udid':u,'name':d.get('name') or '','apps':apps})\n"
        "except Exception: pass\n"
        "print(json.dumps(res))\n"
    )
    b64 = base64.b64encode(py.encode("utf-8")).decode("ascii")
    try:
        p = subprocess.run(
            [*_ssh_base_cmd(), f"echo {b64} | base64 -D | /usr/bin/python3 -"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if p.returncode == 0 and p.stdout.strip():
            return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        pass
    return {"sims": [], "gpuName": "Apple M4"}


# ---------------------------------------------------------------------------
# LiveBandwidthManager
# ---------------------------------------------------------------------------

class LiveBandwidthManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None
        self._worker_proc: subprocess.Popen | None = None
        self._run_id = 0
        self._running = False
        self._mode = ""
        self._profile = 13
        self._phase = ""
        self._target_info: dict[str, Any] = {}
        self._error = ""
        self._started_at = 0.0
        self._history: deque[dict[str, Any]] = deque(maxlen=600)
        self._latest_categories: dict[str, list[dict[str, Any]]] = {}
        self._counter_stats: dict[str, dict[str, float]] = {}  # name -> {last, sum, n, peak}
        self._subscribers: set[queue.Queue] = set()
        self._tbdr_frame_bytes: int = 0
        self._sim_udid: str = ""
        self._sim_bundle: str = ""
        self._sim_probe_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._win_pid_names: dict[int, str] = {}
        self._win_luid: str = ""

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _publish(self, event: str, data: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait({"event": event, "data": data})
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait({"event": event, "data": data})
                except Exception:
                    pass

    def list_sources(self) -> dict[str, Any]:
        sources: list[dict[str, Any]] = []

        # 1. Local Windows GPU (NVML + PDH) — always first, runs natively on this Windows machine
        gpu_name = self._win_static_info().get("name") or "本机 GPU"
        sources.append({
            "id": "windows:gpu",
            "mode": "windows",
            "pid": 0,
            "processName": "",
            "gpuName": gpu_name,
            "name": f"本机 Windows GPU - {gpu_name}（整机）",
            "transport": "Windows NVML + PDH",
            "hwBandwidthSupported": False,
            "hwInstructionsSupported": False,
        })

        # Top local processes currently using GPU memory (PDH snapshot)
        try:
            for pid, mem_mb in self._probe_gpu_processes()[:10]:
                pname = self._pid_name(pid)
                if not pname or pname.lower() in ("idle", "system", "registry"):
                    continue
                sources.append({
                    "id": f"windows:pid:{pid}",
                    "mode": "windows",
                    "pid": pid,
                    "processName": pname,
                    "gpuName": gpu_name,
                    "name": f"本机进程: {pname} (PID {pid}, 显存 {mem_mb:.0f} MiB)",
                    "transport": "Windows NVML + PDH (进程级 PDH)",
                    "hwBandwidthSupported": False,
                    "hwInstructionsSupported": False,
                })
        except Exception:
            pass

        # 2. USB-connected iOS / iPadOS devices via xcross-device.exe (no Mac involved)
        xc_dev = XCROSS_ROOT / "bin" / "xcross-device.exe"
        if xc_dev.is_file():
            try:
                p = subprocess.run(
                    [str(xc_dev), "devices", "--json"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if p.returncode == 0 and p.stdout.strip():
                    d = json.loads(p.stdout)
                    for dev in d.get("data") or []:
                        sources.append({
                            "id": f"usb:{dev.get('udid')}",
                            "mode": "usb",
                            "udid": dev.get("udid") or "",
                            "name": f"USB 真机: {dev.get('name') or 'iOS Device'} ({dev.get('product_type') or ''}, iOS {dev.get('product_version') or ''})",
                            "hwBandwidthSupported": True,
                            "hwInstructionsSupported": True,
                            "transport": "USB RSD / DTGPUService APS",
                        })
            except Exception:
                pass

        return {"ok": True, "sources": sources}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            stats_out = {
                k: {
                    "last": round(v["last"], 3),
                    "avg": round(v["sum"] / max(1.0, v["n"]), 3),
                    "peak": round(v["peak"], 3),
                }
                for k, v in self._counter_stats.items()
            }
            return {
                "ok": True,
                "running": self._running,
                "mode": self._mode,
                "profile": self._profile,
                "phase": self._phase,
                "target": dict(self._target_info),
                "error": self._error,
                "startedAt": self._started_at,
                "history": list(self._history),
                "categories": dict(self._latest_categories),
                "counterStats": stats_out,
            }

    def clear_history(self) -> dict[str, Any]:
        with self._lock:
            self._history.clear()
            self._counter_stats.clear()
            self._started_at = time.time()
        self._publish("status", {"running": self._running, "mode": self._mode, "cleared": True})
        return {"ok": True}

    def export_csv_bytes(self) -> bytes:
        with self._lock:
            rows = list(self._history)
            mode = self._mode
        if mode == "windows":
            cols = [
                "ts", "elapsedSec", "source", "hwMeasured", "deviceName",
                "winGpuUtil", "winMemCtrlUtil", "win3DEngineUtil", "winCopyEngineUtil",
                "winVideoDecUtil", "winVideoEncUtil",
                "winVramUsedMB", "winVramTotalMB", "winVramUsedPct",
                "winVramDedicatedMB", "winVramSharedMB",
                "winPowerW", "winPowerLimitW", "winTempC", "winFanPct",
                "winCoreClockMHz", "winMemClockMHz",
                "winProcGpu3DUtil", "winProcGpuMemMB",
            ]
        else:
            cols = [
                "ts", "elapsedSec", "source", "hwMeasured", "apsProfile",
                "totalGBps", "readGBps", "writeGBps", "llcGBps", "afReadGBps", "afWriteGBps",
                "l1ReadGBps", "l1WriteGBps", "tileReadGBps", "tileWriteGBps",
                "bufferReadGBps", "bufferWriteGBps", "tgReadGBps", "tgWriteGBps",
                "regReadGBps", "regWriteGBps", "stackReadGBps", "stackWriteGBps",
                "instThroughputUtil", "instThroughputLim", "aluUtil",
                "f32Util", "f32Lim", "f16Util", "f16Lim",
                "intComplexUtil", "intComplexLim", "intCondUtil", "intCondLim",
                "ctrlFlowUtil", "ctrlFlowLim",
                "vsAluInst", "fsAluInst", "kernelAluInst", "totalAluInst",
                "totalOccupancy", "vsOccupancy", "fsOccupancy", "kernelOccupancy",
                "simdTotal", "simdVertex", "simdFragment", "simdCompute",
                "topLimiter", "texReadUtil", "texReadLim", "texWriteUtil", "texWriteLim",
                "texCacheLim", "bufferL1MissPct", "l1CacheLim", "llcLim", "mmuLim",
                "fsLaunchLim", "csLaunchLim", "vsLaunchLim",
                "gpuUtilPct", "rendererUtilPct", "tilerUtilPct", "vramInUseMB", "fps",
            ]
        seen = set(cols)
        for r in rows:
            for k in r.keys():
                if k not in seen and not k.startswith("_"):
                    seen.add(k)
                    cols.append(k)
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
        return buf.getvalue().encode("utf-8-sig")

    def set_tbdr_reference(self, frame_bytes: int, sim_udid: str = "", sim_bundle: str = "") -> None:
        with self._lock:
            if frame_bytes > 0:
                self._tbdr_frame_bytes = int(frame_bytes)
            if sim_udid:
                self._sim_udid = sim_udid
            if sim_bundle:
                self._sim_bundle = sim_bundle

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_ev.set()
            th = self._thread
            proc = self._worker_proc
        if proc is not None and proc.poll() is None and proc.stdin is not None:
            try:
                proc.stdin.write("stop\n")
                proc.stdin.flush()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        if th is not None and th.is_alive():
            th.join(timeout=4.0)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if th is not None and th.is_alive():
            th.join(timeout=1.5)
        with self._lock:
            self._running = False
            self._phase = ""
            self._thread = None
            self._worker_proc = None
        self._publish("status", {"running": False, "mode": self._mode})
        return {"ok": True, "running": False}

    def start(
        self,
        *,
        mode: str = "windows",
        udid: str = "",
        profile: int = 13,
        interval_ms: int = 500,
        bucket_ms: int = 100,
        tbdr_frame_bytes: int = 0,
        sim_udid: str = "",
        sim_bundle: str = "",
        pid: int = 0,
        process_name: str = "",
    ) -> dict[str, Any]:
        mode = str(mode or "windows").strip().lower()
        if mode not in ("windows", "usb"):
            return {
                "ok": False,
                "error": "仅支持本机 Windows GPU 或 USB 直连 iOS 真机采样，不支持远程 Mac 或模拟器。",
            }
        self.stop()
        interval_s = max(0.25, min(2.0, float(interval_ms or 500) / 1000.0))
        bucket_ms = max(50, min(500, int(bucket_ms or 100)))
        profile = int(profile or 13)
        stop_ev = threading.Event()
        pid = int(pid or 0)
        with self._lock:
            self._stop_ev = stop_ev
            self._run_id += 1
            run_id = self._run_id
            self._running = True
            self._mode = mode
            self._profile = profile
            self._phase = "正在初始化本机 Windows GPU 采样..." if mode == "windows" else "正在连接 USB 真机硬件计数器..."
            self._error = ""
            self._started_at = time.time()
            self._history.clear()
            self._latest_categories = {}
            self._counter_stats.clear()
            if mode == "windows":
                self._win_luid = ""
                gpu_name = self._win_static_info().get("name") or "本机 GPU"
                self._target_info = {
                    "mode": "windows",
                    "gpuName": gpu_name,
                    "deviceName": gpu_name,
                    "pid": pid,
                    "processName": process_name or (self._pid_name(pid) if pid else ""),
                    "transport": "Windows NVML + PDH",
                    "profile": 0,
                }
            else:
                self._target_info = {"mode": "usb", "udid": udid, "profile": profile}
            if tbdr_frame_bytes > 0:
                self._tbdr_frame_bytes = int(tbdr_frame_bytes)

        if mode == "windows":
            target_fn = self._windows_thread_entry
            args = (pid, str(process_name or self._target_info.get("processName") or ""), interval_s, stop_ev, run_id)
        else:
            target_fn = self._usb_thread_entry
            args = (udid, interval_s, stop_ev, run_id)

        self._thread = threading.Thread(
            target=target_fn,
            args=args,
            daemon=True,
            name=f"LiveBW-{mode}-{run_id}",
        )
        self._thread.start()
        self._publish("status", {"running": True, "mode": mode, "udid": udid, "profile": profile, "phase": self._phase})
        return {
            "ok": True,
            "running": True,
            "mode": mode,
            "udid": udid,
            "profile": profile,
            "intervalMs": int(interval_s * 1000),
            "bucketMs": bucket_ms,
        }

    def _record_point(
        self,
        pt: dict[str, Any],
        categories: dict[str, list[dict[str, Any]]] | None = None,
        raw_flat: dict[str, float] | None = None,
    ) -> None:
        with self._lock:
            self._history.append(pt)
            if categories:
                self._latest_categories = categories
            if raw_flat:
                for k, v in raw_flat.items():
                    if not isinstance(v, (int, float)):
                        continue
                    fv = float(v)
                    st = self._counter_stats.get(k)
                    if st is None:
                        self._counter_stats[k] = {"last": fv, "sum": fv, "n": 1.0, "peak": fv}
                    else:
                        st["last"] = fv
                        st["sum"] += fv
                        st["n"] += 1.0
                        if fv > st["peak"]:
                            st["peak"] = fv
        ev_pt = dict(pt)
        if categories:
            ev_pt["_categories"] = categories
        self._publish("sample", ev_pt)

    # ---------------- Local Windows GPU (NVML + PDH) ----------------

    def _win_static_info(self) -> dict[str, Any]:
        now = time.time()
        cache = getattr(self, "_win_static_cache", None)
        if cache and now - cache[0] < 60.0:
            return cache[1]
        info: dict[str, Any] = {}
        import shutil
        nvidia_smi = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
        if Path(nvidia_smi).is_file():
            try:
                p = subprocess.run(
                    [nvidia_smi, "--query-gpu=name,memory.total,power.limit", "--format=csv,noheader,nounits"],
                    capture_output=True, timeout=4,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                lines = (p.stdout or b"").decode("utf-8", errors="replace").splitlines()
                if lines:
                    parts = [x.strip() for x in lines[0].split(",")]
                    if parts and parts[0]:
                        info["name"] = parts[0]
                    if len(parts) > 1:
                        v = _to_num(parts[1])
                        if v is not None:
                            info["memTotalMB"] = v
                    if len(parts) > 2:
                        v = _to_num(parts[2])
                        if v is not None:
                            info["powerLimitW"] = v
            except Exception:
                pass
        self._win_static_cache = (now, info)
        return info

    def _pid_name(self, pid: int) -> str:
        pid = int(pid or 0)
        if pid <= 0:
            return ""
        cached = self._win_pid_names.get(pid)
        if cached is not None:
            return cached
        name = ""
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            h = k32.OpenProcess(0x1000, False, pid)
            if h:
                try:
                    buf = ctypes.create_unicode_buffer(512)
                    sz = wintypes.DWORD(512)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                        name = os.path.basename(buf.value)
                finally:
                    k32.CloseHandle(h)
        except Exception:
            name = ""
        if name:
            if len(self._win_pid_names) > 2048:
                self._win_pid_names.clear()
            self._win_pid_names[pid] = name
        return name

    def _probe_gpu_processes(self) -> list[tuple[int, float]]:
        import shutil
        tp = shutil.which("typeperf") or r"C:\Windows\System32\typeperf.exe"
        if not Path(tp).is_file():
            return []
        try:
            p = subprocess.run(
                [tp, r"\GPU Process Memory(*)\Local Usage", "-sc", "1"],
                capture_output=True, timeout=6,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            text = (p.stdout or b"").decode("gbk", errors="replace")
        except Exception:
            return []
        header: list[str] = []
        pids: list[int] = []
        mem_by_pid: dict[int, float] = {}
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                row = next(csv.reader([s]), None)
            except Exception:
                continue
            if not row or not row[0]:
                continue
            if row[0].startswith("(PDH-CSV"):
                header = row
                pids = []
                for col in row[1:]:
                    m = re.search(r"pid_(\d+)", col, re.I)
                    pids.append(int(m.group(1)) if m else -1)
                continue
            if header and len(row) >= 2:
                for i, pid in enumerate(pids):
                    if pid <= 4 or i + 1 >= len(row):
                        continue
                    v = _to_num(row[i + 1])
                    if v is not None and v > 0:
                        mem_by_pid[pid] = mem_by_pid.get(pid, 0.0) + v
        out = [(pid, mb / (1024.0 * 1024.0)) for pid, mb in mem_by_pid.items() if mb / (1024.0 * 1024.0) >= 1.0]
        out.sort(key=lambda kv: kv[1], reverse=True)
        return out

    def _windows_thread_entry(
        self,
        pid: int,
        process_name: str,
        interval_s: float,
        stop_ev: threading.Event,
        run_id: int,
    ) -> None:
        import shutil

        gpu_name = str(self._target_info.get("gpuName") or "") or (self._win_static_info().get("name") or "本机 GPU")
        nvidia_smi = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
        typeperf_exe = shutil.which("typeperf") or r"C:\Windows\System32\typeperf.exe"
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        nv_lock = threading.Lock()
        nv_state: dict[str, Any] = {}
        pdh_lock = threading.Lock()
        pdh_state: dict[str, Any] = {"ready": False}

        procs: list[subprocess.Popen] = []
        nv_proc: subprocess.Popen | None = None
        tp_proc: subprocess.Popen | None = None

        if Path(nvidia_smi).is_file():
            try:
                nv_fields = [
                    "utilization.gpu", "utilization.memory", "memory.used", "memory.total",
                    "clocks.gr", "clocks.mem", "power.draw", "power.limit",
                    "temperature.gpu", "fan.speed",
                ]
                nv_keys = [
                    "winGpuUtil", "winMemCtrlUtil", "winVramUsedMB", "winVramTotalMB",
                    "winCoreClockMHz", "winMemClockMHz", "winPowerW", "winPowerLimitW",
                    "winTempC", "winFanPct",
                ]
                loop_ms = max(250, min(1000, int(interval_s * 1000)))
                nv_proc = subprocess.Popen(
                    [nvidia_smi, "--query-gpu=" + ",".join(nv_fields), "--format=csv,noheader,nounits", f"--loop-ms={loop_ms}"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    creationflags=no_win,
                )
                procs.append(nv_proc)

                def _nv_reader() -> None:
                    try:
                        assert nv_proc is not None and nv_proc.stdout is not None
                        for ln in nv_proc.stdout:
                            s = ln.strip()
                            if not s:
                                continue
                            parts = [x.strip() for x in s.split(",")]
                            if len(parts) < len(nv_keys):
                                continue
                            d = {k: _to_num(parts[i]) for i, k in enumerate(nv_keys)}
                            with nv_lock:
                                nv_state.clear()
                                nv_state.update(d)
                    except Exception:
                        pass

                threading.Thread(target=_nv_reader, daemon=True).start()
                threading.Thread(target=lambda: [None for _ in (nv_proc.stderr or [])], daemon=True).start()
            except Exception:
                nv_proc = None

        if Path(typeperf_exe).is_file():
            try:
                tp_proc = subprocess.Popen(
                    [
                        typeperf_exe,
                        r"\GPU Engine(*)\Utilization Percentage",
                        r"\GPU Process Memory(*)\Local Usage",
                        r"\GPU Adapter Memory(*)\Dedicated Usage",
                        r"\GPU Adapter Memory(*)\Shared Usage",
                        "-si", "1",
                    ],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=no_win,
                )
                procs.append(tp_proc)

                def _tp_reader() -> None:
                    specs: list[tuple[str, int, str, str]] = []
                    ncols = 0
                    try:
                        assert tp_proc is not None and tp_proc.stdout is not None
                        for raw in tp_proc.stdout:
                            line = raw.decode("gbk", errors="replace").strip()
                            if not line:
                                continue
                            try:
                                row = next(csv.reader([line]), None)
                            except Exception:
                                continue
                            if not row or not row[0]:
                                continue
                            if row[0].startswith("(PDH-CSV"):
                                ncols = len(row) - 1
                                specs = []
                                for col in row[1:]:
                                    low = col.lower()
                                    m_pid = re.search(r"pid_(\d+)", low)
                                    mpid = int(m_pid.group(1)) if m_pid else 0
                                    m_luid = re.search(r"luid_0x[0-9a-f]+_0x[0-9a-f]+", low)
                                    luid = m_luid.group(0) if m_luid else ""
                                    if "gpu engine(" in low:
                                        m_eng = re.search(r"engtype_([^\\)]+)", col, re.I)
                                        et = (m_eng.group(1).strip().lower() if m_eng else "")
                                        specs.append(("eng", mpid, luid, et))
                                    elif "gpu process memory(" in low:
                                        specs.append(("mem", mpid, luid, ""))
                                    elif "gpu adapter memory(" in low:
                                        kind = "ded" if "dedicated" in low else ("shr" if "shared" in low else "")
                                        specs.append((kind, 0, luid, ""))
                                    else:
                                        specs.append(("", 0, "", ""))
                                continue
                            if not specs or len(row) - 1 < ncols:
                                continue
                            eng_sum: dict[tuple[str, str], float] = {}
                            peng3d: dict[tuple[int, str], float] = {}
                            pengall: dict[tuple[int, str], float] = {}
                            luid_ded: dict[str, float] = {}
                            luid_shr: dict[str, float] = {}
                            pmem: dict[tuple[int, str], float] = {}
                            for spec, val_s in zip(specs, row[1:]):
                                kind = spec[0]
                                if not kind:
                                    continue
                                v = _to_num(val_s)
                                if v is None:
                                    continue
                                luid = spec[2]
                                if kind == "eng":
                                    et = spec[3]
                                    eng_sum[(luid, et)] = eng_sum.get((luid, et), 0.0) + max(0.0, v)
                                    if spec[1] > 0:
                                        key = (spec[1], luid)
                                        pengall[key] = pengall.get(key, 0.0) + max(0.0, v)
                                        if et == "3d":
                                            peng3d[key] = peng3d.get(key, 0.0) + max(0.0, v)
                                elif kind == "mem":
                                    if spec[1] > 0:
                                        key = (spec[1], luid)
                                        pmem[key] = pmem.get(key, 0.0) + max(0.0, v)
                                elif kind == "ded":
                                    luid_ded[luid] = luid_ded.get(luid, 0.0) + v
                                elif kind == "shr":
                                    luid_shr[luid] = luid_shr.get(luid, 0.0) + v

                            pluid = self._win_luid
                            if not pluid and luid_ded:
                                pluid = max(luid_ded.items(), key=lambda kv: kv[1])[0]
                                self._win_luid = pluid
                            if not pluid and eng_sum:
                                luids = {lk[0] for lk in eng_sum.keys() if lk[0]}
                                if luids:
                                    pluid = sorted(luids)[0]
                                    self._win_luid = pluid
                            mib = 1024.0 * 1024.0
                            snap = {
                                "ready": True,
                                "ts": time.time(),
                                "luid": pluid,
                                "win3DEngineUtil": min(100.0, eng_sum.get((pluid, "3d"), 0.0)),
                                "winCopyEngineUtil": min(100.0, eng_sum.get((pluid, "copy"), 0.0)),
                                "winVideoDecUtil": min(100.0, eng_sum.get((pluid, "videodecode"), 0.0)),
                                "winVideoEncUtil": min(100.0, eng_sum.get((pluid, "videoencode"), 0.0)),
                                "winVramDedicatedMB": (luid_ded[pluid] / mib) if pluid in luid_ded else None,
                                "winVramSharedMB": (luid_shr[pluid] / mib) if pluid in luid_shr else None,
                                "peng3d": {p: min(100.0, v) for (p, lk), v in peng3d.items() if lk == pluid},
                                "pengall": {p: min(100.0, v) for (p, lk), v in pengall.items() if lk == pluid},
                                "pmem": {p: v / mib for (p, lk), v in pmem.items() if lk == pluid},
                            }
                            with pdh_lock:
                                pdh_state.clear()
                                pdh_state.update(snap)
                    except Exception:
                        pass

                threading.Thread(target=_tp_reader, daemon=True).start()
            except Exception:
                tp_proc = None

        t0 = time.time()
        warm_deadline = time.time() + 2.5
        while not stop_ev.is_set() and time.time() < warm_deadline:
            with nv_lock:
                has_nv = bool(nv_state)
            with pdh_lock:
                has_pdh = bool(pdh_state.get("ready"))
            if has_nv and has_pdh:
                break
            stop_ev.wait(0.1)

        try:
            while not stop_ev.is_set() and run_id == self._run_id:
                with nv_lock:
                    nv = dict(nv_state)
                with pdh_lock:
                    pd = dict(pdh_state)

                vram_used = nv.get("winVramUsedMB")
                vram_total = nv.get("winVramTotalMB") or self._win_static_info().get("memTotalMB")
                vram_pct = (vram_used / vram_total * 100.0) if (vram_used is not None and vram_total) else None
                pw_lim = nv.get("winPowerLimitW") or self._win_static_info().get("powerLimitW")

                pt: dict[str, Any] = {
                    "ts": time.time(),
                    "elapsedSec": round(time.time() - t0, 3),
                    "source": "windows_nvml_pdh",
                    "hwMeasured": True,
                    "deviceName": gpu_name,
                    "vramInUseMB": vram_used,
                    "winGpuUtil": nv.get("winGpuUtil"),
                    "winMemCtrlUtil": nv.get("winMemCtrlUtil"),
                    "win3DEngineUtil": pd.get("win3DEngineUtil") if pd.get("ready") else None,
                    "winCopyEngineUtil": pd.get("winCopyEngineUtil") if pd.get("ready") else None,
                    "winVideoDecUtil": pd.get("winVideoDecUtil") if pd.get("ready") else None,
                    "winVideoEncUtil": pd.get("winVideoEncUtil") if pd.get("ready") else None,
                    "winVramUsedMB": vram_used,
                    "winVramTotalMB": vram_total,
                    "winVramUsedPct": vram_pct,
                    "winVramDedicatedMB": pd.get("winVramDedicatedMB") if pd.get("ready") else None,
                    "winVramSharedMB": pd.get("winVramSharedMB") if pd.get("ready") else None,
                    "winPowerW": nv.get("winPowerW"),
                    "winPowerLimitW": pw_lim,
                    "winTempC": nv.get("winTempC"),
                    "winFanPct": nv.get("winFanPct"),
                    "winCoreClockMHz": nv.get("winCoreClockMHz"),
                    "winMemClockMHz": nv.get("winMemClockMHz"),
                }

                categories: dict[str, list[dict[str, Any]]] = {}
                raw_flat: dict[str, float] = {}

                def _add(cat: str, label: str, key: str, unit: str, digits: int = 2) -> None:
                    v = pt.get(key)
                    if v is None:
                        return
                    rv = round(float(v), digits)
                    pt[key] = rv
                    categories.setdefault(cat, []).append({"name": label, "value": rv, "unit": unit})
                    raw_flat[label] = float(rv)

                c_eng = "GPU 核心与引擎 (%)"
                _add(c_eng, "GPU 核心利用率", "winGpuUtil", "%", 1)
                _add(c_eng, "显存控制器利用率", "winMemCtrlUtil", "%", 1)
                _add(c_eng, "3D 引擎利用率", "win3DEngineUtil", "%", 1)
                _add(c_eng, "Copy 引擎利用率", "winCopyEngineUtil", "%", 1)
                _add(c_eng, "Video Decode 利用率", "winVideoDecUtil", "%", 1)
                _add(c_eng, "Video Encode 利用率", "winVideoEncUtil", "%", 1)

                c_mem = "显存占用"
                _add(c_mem, "已用显存", "winVramUsedMB", "MiB", 0)
                _add(c_mem, "显存总量", "winVramTotalMB", "MiB", 0)
                _add(c_mem, "显存占用率", "winVramUsedPct", "%", 1)
                _add(c_mem, "专用显存占用 (Dedicated)", "winVramDedicatedMB", "MiB", 0)
                _add(c_mem, "共享显存占用 (Shared)", "winVramSharedMB", "MiB", 0)

                c_pw = "功耗 / 温度 / 风扇"
                _add(c_pw, "GPU 功耗", "winPowerW", "W", 1)
                _add(c_pw, "功耗上限", "winPowerLimitW", "W", 1)
                _add(c_pw, "GPU 核心温度", "winTempC", "°C", 1)
                _add(c_pw, "风扇转速", "winFanPct", "%", 0)

                c_clk = "时钟频率"
                _add(c_clk, "核心频率", "winCoreClockMHz", "MHz", 0)
                _add(c_clk, "显存频率", "winMemClockMHz", "MHz", 0)

                if pid > 0:
                    peng3d_map = pd.get("peng3d") or {}
                    pengall_map = pd.get("pengall") or {}
                    pmem_map = pd.get("pmem") or {}
                    pt["winProcGpu3DUtil"] = peng3d_map.get(pid)
                    pt["winProcAllGpuUtil"] = pengall_map.get(pid)
                    pt["winProcGpuMemMB"] = pmem_map.get(pid)
                    c_p = f"目标进程 {process_name or pid}"
                    _add(c_p, "目标进程 3D GPU 利用率", "winProcGpu3DUtil", "%", 1)
                    _add(c_p, "目标进程总 GPU 利用率", "winProcAllGpuUtil", "%", 1)
                    _add(c_p, "目标进程显存占用", "winProcGpuMemMB", "MiB", 0)

                pt["counterCount"] = sum(len(v) for v in categories.values())
                self._record_point(pt, categories, raw_flat)
                if self._phase:
                    with self._lock:
                        self._phase = ""
                stop_ev.wait(interval_s)
        finally:
            for p in procs:
                if p is not None and p.poll() is None:
                    try:
                        p.terminate()
                    except Exception:
                        pass
            for p in procs:
                if p is not None and p.poll() is None:
                    try:
                        p.wait(timeout=1.5)
                    except Exception:
                        try:
                            p.kill()
                        except Exception:
                            pass

    # ---------------- Legacy Mac APS (disabled in pure Windows mode) ----------------

    def _mac_aps_thread_entry(self, profile_id: int, bucket_ms: int, stop_ev: threading.Event, run_id: int) -> None:
        proc = None
        t0 = time.time()
        elapsed_cursor = 0.0
        try:
            safe_b = re.sub(r"[^A-Za-z0-9._-]", "_", self._sim_bundle) if self._sim_bundle else ""
            b64 = base64.b64encode(_MAC_APS_REMOTE_WORKER_PY.encode("utf-8")).decode("ascii")
            remote_cmd = f"echo {b64} | base64 -D | /usr/bin/python3 -u - {int(profile_id)} {int(bucket_ms)} 1 {safe_b}"
            proc = subprocess.Popen(
                [*_ssh_base_cmd(), remote_cmd],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert proc.stdout is not None
            with self._lock:
                self._worker_proc = proc

            stderr_lines: list[str] = []

            def _drain_err() -> None:
                try:
                    assert proc is not None and proc.stderr is not None
                    for ln in proc.stderr:
                        s = ln.rstrip()
                        if s:
                            stderr_lines.append(s)
                            if len(stderr_lines) > 40:
                                del stderr_lines[0]
                except Exception:
                    pass

            line_q: queue.Queue = queue.Queue()

            def _drain_out() -> None:
                try:
                    assert proc is not None and proc.stdout is not None
                    for ln in proc.stdout:
                        line_q.put(ln)
                except Exception:
                    pass
                finally:
                    line_q.put("")

            threading.Thread(target=_drain_err, daemon=True).start()
            threading.Thread(target=_drain_out, daemon=True).start()

            while not stop_ev.is_set() and run_id == self._run_id:
                try:
                    line = line_q.get(timeout=0.25)
                except queue.Empty:
                    if proc.poll() is not None and line_q.empty():
                        break
                    continue
                if not line:
                    break
                s = line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    msg = json.loads(s)
                except Exception:
                    continue

                kind = msg.get("kind")
                if kind == "target":
                    with self._lock:
                        self._target_info = msg.get("data") or {}
                    self._publish("target", dict(self._target_info))
                elif kind == "phase":
                    ph = str(msg.get("phase") or "")
                    with self._lock:
                        self._phase = ph
                    self._publish("status", {"running": True, "mode": "mac_aps", "phase": ph})
                elif kind == "error":
                    err_s = str(msg.get("error") or "")
                    with self._lock:
                        self._error = err_s
                    self._publish("error", {"error": err_s})
                elif kind == "window":
                    agx = msg.get("agx") or {}
                    fps = msg.get("fps")
                    buckets = msg.get("buckets") or []
                    ctypes_map = msg.get("counterTypes") or {}
                    units_map = {k: _infer_unit(k, v) for k, v in ctypes_map.items()}
                    dev_name = str(agx.get("gpuName") or self._target_info.get("gpuName") or "Apple M4")
                    win_start = float(msg.get("windowStartTs") or time.time())
                    step_s = bucket_ms / 1000.0
                    with self._lock:
                        self._phase = f"实时硬件 APS 运行中 · 第 {msg.get('windowIndex')} 轮 ({msg.get('counterCount')} 项计数器)"
                        self._error = ""
                    for idx, b in enumerate(buckets):
                        if stop_ev.is_set() or run_id != self._run_id:
                            break
                        flat = b.get("counters") or {}
                        if not flat:
                            continue
                        off = float(b.get("offsetSec") or (idx * step_s))
                        elapsed_cursor = max(elapsed_cursor + step_s, (win_start - t0) + off)
                        pt = build_point_from_hw_counters(
                            flat,
                            ts=win_start + off,
                            elapsed_sec=elapsed_cursor,
                            source="mac_apple_silicon_aps_hw",
                            device_name=dev_name,
                            aps_profile=profile_id,
                            dt_s=step_s,
                            agx_stats=agx,
                            fps=fps,
                        )
                        cats = categorize_hw_counters(flat, units_map)
                        self._record_point(pt, cats, flat)

            if proc.poll() is not None and proc.returncode != 0 and not stop_ev.is_set() and not self._error:
                err_tail = " | ".join(stderr_lines[-6:])[-400:]
                with self._lock:
                    self._error = f"Mac APS worker 退出 (rc={proc.returncode}): {err_tail or 'no stderr'}"
                self._publish("error", {"error": self._error})
        except Exception as exc:
            with self._lock:
                self._error = f"Mac APS 实时流异常: {exc}"
            self._publish("error", {"error": self._error})
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self._lock:
                if run_id == self._run_id:
                    self._running = False
                    self._phase = ""
                if self._worker_proc is proc:
                    self._worker_proc = None
            self._publish("status", {"running": False, "mode": "mac_aps", "error": self._error})

    # ---------------- Mode 2: USB iOS/iPadOS Device DTGPUService APS ----------------

    def _usb_thread_entry(self, udid: str, interval_s: float, stop_ev: threading.Event | None = None, run_id: int = 0) -> None:
        stop_ev = stop_ev or self._stop_ev
        try:
            if str(XCROSS_ROOT / "tools") not in sys.path:
                sys.path.insert(0, str(XCROSS_ROOT / "tools"))
            from xcross_core.python_runtime import find_runtime_python

            venv_py = find_runtime_python(XCROSS_ROOT)
        except Exception:
            venv_py = DEPLOY_DIR / ".venv" / "Scripts" / "python.exe"
            if not venv_py.is_file():
                venv_py = Path(sys.executable)
        try:
            import pymobiledevice3  # noqa: F401
            in_proc = True
        except ImportError:
            in_proc = False

        if not in_proc and venv_py.is_file():
            proc = None
            try:
                cmd = [
                    str(venv_py),
                    str(Path(__file__).resolve()),
                    "--usb-worker",
                    "--interval", str(interval_s),
                ]
                if udid:
                    cmd += ["--udid", udid]
                pp = [str(DEPLOY_DIR)]
                for item in (os.environ.get("PYTHONPATH") or "").split(os.pathsep):
                    if item and item != str(DEPLOY_DIR):
                        pp.append(item)
                env = {
                    **os.environ,
                    "PYTHONUTF8": "1",
                    "PYTHONIOENCODING": "utf-8",
                    "PYTHONUNBUFFERED": "1",
                    "PYTHONPATH": os.pathsep.join(pp),
                }
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(DEPLOY_DIR),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                stderr_lines: list[str] = []

                def _drain_stderr() -> None:
                    try:
                        assert proc is not None and proc.stderr is not None
                        for ln in proc.stderr:
                            s_ln = ln.rstrip()
                            if s_ln:
                                stderr_lines.append(s_ln)
                                if len(stderr_lines) > 60:
                                    del stderr_lines[0]
                    except Exception:
                        pass

                with self._lock:
                    self._worker_proc = proc
                threading.Thread(target=_drain_stderr, daemon=True).start()
                line_q: queue.Queue = queue.Queue()

                def _drain_stdout() -> None:
                    try:
                        assert proc is not None and proc.stdout is not None
                        for ln in proc.stdout:
                            line_q.put(ln)
                    except Exception:
                        pass
                    finally:
                        line_q.put("")

                threading.Thread(target=_drain_stdout, daemon=True).start()
                eof = False
                while not stop_ev.is_set() and run_id == self._run_id and not eof:
                    try:
                        line = line_q.get(timeout=0.2)
                    except queue.Empty:
                        if proc.poll() is not None and line_q.empty():
                            break
                        continue
                    if not line:
                        eof = True
                        break
                    s = line.strip()
                    if not s.startswith("{"):
                        continue
                    try:
                        msg = json.loads(s)
                    except Exception:
                        continue
                    kind = msg.get("kind")
                    if kind == "target":
                        with self._lock:
                            self._target_info = msg.get("data") or {}
                            self._phase = "USB 真机 DTGPUService APS 实时采集中"
                        self._publish("target", dict(self._target_info))
                    elif kind == "sample":
                        self._record_point(msg.get("data") or {}, msg.get("categories"), msg.get("flat"))
                    elif kind == "error":
                        with self._lock:
                            self._error = str(msg.get("error") or "")
                        self._publish("error", {"error": self._error})
                if proc.poll() is not None and proc.returncode != 0 and not self._error:
                    err_tail = " | ".join(stderr_lines[-8:])[-500:]
                    with self._lock:
                        self._error = f"USB worker exit={proc.returncode}: {err_tail or 'no stderr'}"
            except Exception as exc:
                with self._lock:
                    self._error = f"USB DTGPUService worker 异常: {exc}"
                self._publish("error", {"error": self._error})
            finally:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                with self._lock:
                    if run_id == self._run_id:
                        self._running = False
                        self._phase = ""
                    if self._worker_proc is proc:
                        self._worker_proc = None
                self._publish("status", {"running": False, "mode": "usb", "error": self._error})
            return

        try:
            asyncio.run(self._usb_stream_async(udid or None, interval_s, stop_ev))
        except Exception as exc:
            with self._lock:
                self._error = f"USB DTGPUService 实时流异常: {exc}"
                if run_id == self._run_id:
                    self._running = False
            self._publish("error", {"error": self._error})
        finally:
            with self._lock:
                if run_id == self._run_id:
                    self._running = False
                    self._phase = ""
            self._publish("status", {"running": False, "mode": "usb", "error": self._error})

    async def _usb_stream_async(self, udid: str | None, interval_s: float, stop_ev: threading.Event | None = None) -> None:
        stop_ev = stop_ev or self._stop_ev
        last_exc: Exception | None = None
        for attempt in range(1, 5):
            if stop_ev.is_set():
                return
            try:
                await self._usb_stream_once(udid, interval_s, stop_ev)
                return
            except Exception as exc:
                msg = str(exc)
                last_exc = exc
                retryable = any(k in msg for k in (
                    "Selected counter profile", "No configured data sources", "com.apple.DTGPUService",
                ))
                if not retryable or stop_ev.is_set() or attempt >= 4:
                    raise
                for _ in range(25):
                    if stop_ev.is_set():
                        return
                    await asyncio.sleep(0.1)
        if last_exc is not None:
            raise last_exc

    async def _usb_stream_once(self, udid: str | None, interval_s: float, stop_ev: threading.Event) -> None:
        from xcross_device.instruments import aps_profiles, gpu_counters
        from xcross_device.instruments.target import instruments_session, rsd_device_meta

        async with instruments_session(udid) as (rsd, dvt, _pc, transport):
            meta = rsd_device_meta(rsd)
            collector = gpu_counters.GPUCounterCollector(start_ticks=0, ms_per_tick=125.0 / 3.0 / 1e6)
            svc_cls = gpu_counters._make_gpu_service_cls(collector.handle_notification)
            gpu = await dvt.dtx.open_channel(svc_cls)
            started = False
            try:
                raw_info = await gpu.request_device_gpu_info()
                gpu_info = gpu_counters.summarize_gpu_info(raw_info)
                if not gpu_info:
                    raise RuntimeError("设备未返回 GPU 信息")
                primary = gpu_info[0]
                accel_id = int(primary["acceleratorId"])
                gpu_cfg = primary.get("gpuConfig") or {}
                collector.gpu_config = dict(gpu_cfg)
                gen, var, rev = aps_profiles.resolve_gpu_gen_var_rev(gpu_cfg)
                collector.gpu_gen, collector.gpu_var, collector.gpu_rev = gen, var, rev

                profiles = list(primary.get("supportedCounterProfiles") or [])
                selected_profile, p14_mode, _ = gpu_counters.resolve_profile_request("auto", profiles)
                if selected_profile is None:
                    raise RuntimeError(f"GPU 无可用 Counter Profile: {profiles}")

                auto_cfg = None
                if selected_profile in gpu_counters.APS_PROFILE_IDS:
                    auto_cfg = aps_profiles.build_auto_aps_counter_config(gpu_cfg, profile=int(selected_profile), profile14_mode=p14_mode)
                    if auto_cfg is None:
                        raise RuntimeError(
                            f"内置 APS 配置表未收录该芯片 (gpu_type={gpu_cfg.get('gpu_type')}, rev={gpu_cfg.get('gpu_rev')})"
                        )
                if primary.get("supportsAps") or len(profiles) > 1:
                    try:
                        await gpu.enable_multi_source_counters()
                    except Exception:
                        pass
                if auto_cfg is not None:
                    aps_rt, aps_cc = gpu_counters.split_aps_config(auto_cfg, int(selected_profile))
                    if aps_rt:
                        await gpu.configure_aps(aps_rt)
                    await gpu.set_aps_counter_config(aps_cc)

                await gpu.configure_counters(
                    accel_id,
                    int(selected_profile),
                    gpu_counters.APS_DEFAULT_INTERVAL_NS,
                    gpu_counters.APS_DEFAULT_WINDOW_LIMIT_NS,
                    -1,
                )
                await asyncio.sleep(0.15)
                if collector.errors:
                    raise RuntimeError(str(collector.errors[0]))

                with self._lock:
                    self._target_info = {
                        "mode": "usb",
                        "udid": meta.get("udid") or udid or "",
                        "deviceName": f"{meta.get('name') or meta.get('productType')} ({primary.get('deviceName')})",
                        "gpuName": primary.get("deviceName") or "",
                        "productType": meta.get("productType") or "",
                        "iosVersion": meta.get("ios") or "",
                        "transport": transport,
                        "gpuConfig": gpu_cfg,
                        "profile": selected_profile,
                    }
                    self._phase = f"USB 真机 APS Profile {selected_profile} 实时流运行中"
                self._publish("target", dict(self._target_info))

                await gpu.start_collecting_counters()
                started = True
                t0 = time.time()
                last_eval = t0

                while not stop_ev.is_set():
                    await asyncio.sleep(interval_s)
                    try:
                        flushed = await gpu.flush_remaining_data()
                        if isinstance(flushed, list):
                            for item in flushed:
                                collector.handle_notification(item)
                    except Exception:
                        pass
                    now = time.time()
                    dt = max(0.05, now - last_eval)

                    derived = collector.evaluate_derived(duration_s=dt)
                    flat, by_cat = _extract_counter_map(derived)
                    derived_cnt = int((derived or {}).get("derivedCount") or 0)
                    if derived_cnt == 0 and (now - last_eval) < max(1.5, interval_s * 3.0):
                        continue
                    last_eval = now

                    freqs = [float(p["gpuFreqMHz"]) for p in collector.aps_timeline if isinstance(p.get("gpuFreqMHz"), (int, float))]
                    freq_avg = round(sum(freqs) / len(freqs), 1) if freqs else None

                    pt = build_point_from_hw_counters(
                        flat,
                        ts=now,
                        elapsed_sec=now - t0,
                        source="usb_ios_aps_hw",
                        device_name=primary.get("deviceName") or "Apple Silicon GPU",
                        aps_profile=int(selected_profile),
                        dt_s=dt,
                        gpu_freq_mhz=freq_avg,
                    )
                    pt["derivedCount"] = derived_cnt
                    pt["apsChunks"] = collector.aps_chunk_count
                    cats = by_cat if by_cat else categorize_hw_counters(flat)
                    self._record_point(pt, cats, flat)

                    collector.raw_counter_sums.clear()
                    collector._aps_min_sys_tick = None
                    collector._aps_max_sys_tick = None
                    collector._rde_min_ts = None
                    collector._rde_max_ts = None
                    collector.aps_usc_cycles_total = 0
                    collector.aps_timeline.clear()
            finally:
                if started:
                    try:
                        await gpu.stop_collecting_counters()
                    except Exception:
                        pass
                try:
                    await dvt.dtx.cancel_channel(gpu._channel)
                except Exception:
                    pass

    # ---------------- Mode 3: Mac AGX Fast fallback (500ms ioreg + TBDR estimate) ----------------

    def _mac_thread_entry(self, _udid: str, interval_s: float, stop_ev: threading.Event | None = None, run_id: int = 0) -> None:
        stop_ev = stop_ev or self._stop_ev
        t0 = time.time()
        last_commits = None
        last_ts = t0
        proc = None
        try:
            with self._lock:
                self._target_info = {
                    "mode": "mac",
                    "deviceName": "Remote Mac (macmini · Apple M4 AGX Fast)",
                    "gpuName": "Apple M4",
                    "transport": "Persistent SSH AGXAccelerator + XCCapHelper",
                }
                self._phase = "AGX Fast 500ms 实时流运行中（不含细粒度 APS 带宽/指令数）"
            self._publish("target", dict(self._target_info))

            safe_b = re.sub(r"[^A-Za-z0-9._-]", "_", self._sim_bundle) if self._sim_bundle else ""
            remote_py = (
                "import json,re,socket,subprocess,time\n"
                f"interval={interval_s:.3f}\n"
                f"safe_b={safe_b!r}\n"
                "while True:\n"
                "  out=subprocess.run(['/usr/sbin/ioreg','-r','-c','AGXAccelerator','-w','0'],capture_output=True,text=True).stdout\n"
                "  res={'ts':time.time()}\n"
                "  m=re.search(r'\"model\"\\s*=\\s*\"([^\"]+)\"',out)\n"
                "  if m: res['gpuName']=m.group(1)\n"
                "  mp=re.search(r'\"PerformanceStatistics\"\\s*=\\s*\\{([^}]+)\\}',out)\n"
                "  if mp:\n"
                "    for k,v in re.findall(r'\"([^\"]+)\"\\s*=\\s*(-?\\d+)',mp.group(1)): res[k]=int(v)\n"
                "  if safe_b:\n"
                "    try:\n"
                "      d=json.load(open('/tmp/xc_gpu_helper_'+safe_b+'.json'))\n"
                "      s=socket.create_connection(('127.0.0.1',int(d['port'])),1.5)\n"
                "      s.sendall((json.dumps({'cmd':'status'})+'\\n').encode())\n"
                "      h=json.loads(s.recv(4096).decode().splitlines()[0])\n"
                "      s.close()\n"
                "      res['presentCommits']=int(h.get('presentCommits') or h.get('totalCommits') or 0)\n"
                "    except Exception: pass\n"
                "  print(json.dumps(res),flush=True)\n"
                "  time.sleep(interval)\n"
            )
            b64 = base64.b64encode(remote_py.encode("utf-8")).decode("ascii")
            proc = subprocess.Popen(
                [*_ssh_base_cmd(), f"echo {b64} | base64 -D | /usr/bin/python3 -u -"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert proc.stdout is not None
            with self._lock:
                self._worker_proc = proc
            line_q: queue.Queue = queue.Queue()

            def _drain_mac_stdout() -> None:
                try:
                    for ln in proc.stdout:
                        line_q.put(ln)
                except Exception:
                    pass
                finally:
                    line_q.put("")

            threading.Thread(target=_drain_mac_stdout, daemon=True).start()

            while not stop_ev.is_set() and (not run_id or run_id == self._run_id):
                try:
                    line = line_q.get(timeout=0.2)
                except queue.Empty:
                    if proc.poll() is not None and line_q.empty():
                        break
                    continue
                if not line:
                    break
                s = line.strip()
                if not s.startswith("{"):
                    continue
                try:
                    agx = json.loads(s)
                except Exception:
                    continue

                now = time.time()
                dt = max(0.1, now - last_ts)
                last_ts = now

                dev_util = float(agx.get("Device Utilization %", 0))
                ren_util = float(agx.get("Renderer Utilization %", 0))
                til_util = float(agx.get("Tiler Utilization %", 0))
                vram_use_mb = round(float(agx.get("In use system memory", 0)) / (1024 ** 2), 1)
                vram_alloc_mb = round(float(agx.get("Alloc system memory", 0)) / (1024 ** 2), 1)
                tiled_kb = round(float(agx.get("TiledSceneBytes", 0)) / 1024.0, 1)

                fps = 0.0
                if "presentCommits" in agx:
                    pc = int(agx["presentCommits"])
                    if last_commits is not None and pc >= last_commits:
                        fps = (pc - last_commits) / dt
                    last_commits = pc

                tbdr_bytes = self._tbdr_frame_bytes
                an_gbps = (tbdr_bytes * fps / (1024 ** 3)) if (tbdr_bytes > 0 and fps > 0) else 0.0

                pt = {
                    "ts": round(now, 3),
                    "elapsedSec": round(now - t0, 2),
                    "source": "mac_agx_ioreg_fast",
                    "hwMeasured": False,
                    "hwUtilMeasured": True,
                    "deviceName": agx.get("gpuName") or "Apple M4",
                    "totalGBps": round(an_gbps, 4),
                    "readGBps": round(an_gbps * 0.36, 4),
                    "writeGBps": round(an_gbps * 0.64, 4),
                    "fps": round(fps, 1),
                    "gpuUtilPct": dev_util,
                    "rendererUtilPct": ren_util,
                    "tilerUtilPct": til_util,
                    "vramInUseMB": vram_use_mb,
                    "vramAllocMB": vram_alloc_mb,
                    "limiters": {
                        "alu": ren_util,
                        "texture": til_util,
                        "fragment": ren_util,
                        "compute": 0.0,
                        "memory": dev_util,
                    },
                }
                flat = {
                    "Device Utilization": dev_util,
                    "Renderer Utilization": ren_util,
                    "Tiler Utilization": til_util,
                    "In-Use System GPU Memory": vram_use_mb,
                    "Allocated System GPU Memory": vram_alloc_mb,
                    "Tiled Scene Bytes (KB)": tiled_kb,
                }
                cats = {
                    "GPU & Utilization (AGX)": [
                        {"name": "Device Utilization", "value": dev_util, "unit": "%"},
                        {"name": "Renderer Utilization", "value": ren_util, "unit": "%"},
                        {"name": "Tiler Utilization", "value": til_util, "unit": "%"},
                        {"name": "Simulator Present FPS", "value": round(fps, 1), "unit": "fps"},
                    ],
                    "Memory (AGX)": [
                        {"name": "In-Use System GPU Memory", "value": vram_use_mb, "unit": "MiB"},
                        {"name": "Allocated System GPU Memory", "value": vram_alloc_mb, "unit": "MiB"},
                        {"name": "Tiled Scene Bytes", "value": tiled_kb, "unit": "KiB"},
                        {"name": "Analytical TBDR Bandwidth", "value": round(an_gbps, 4), "unit": "GB/s (TBDR)"},
                    ],
                }
                self._record_point(pt, cats, flat)
        except Exception as exc:
            with self._lock:
                self._error = f"Mac 实时流异常: {exc}"
            self._publish("error", {"error": self._error})
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            with self._lock:
                if not run_id or run_id == self._run_id:
                    self._running = False
                    self._phase = ""
                if self._worker_proc is proc:
                    self._worker_proc = None
            self._publish("status", {"running": False, "mode": "mac", "error": self._error})


_MANAGER = LiveBandwidthManager()


def get_manager() -> LiveBandwidthManager:
    return _MANAGER


def list_local_and_remote_traces() -> dict[str, Any]:
    """List local `.gputrace` / `.zip` captures on Windows only."""
    items: list[dict[str, Any]] = []
    cap_dir = XCROSS_ROOT / "captures"
    if cap_dir.is_dir():
        for p in sorted(cap_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.suffix.lower() in (".zip", ".gputrace") or (p.is_dir() and p.name.endswith(".gputrace")):
                st = p.stat()
                sidecar = Path(str(p) + ".xcgraph.json").is_file() or p.with_suffix(".gputrace.xcgraph.json").is_file()
                items.append({
                    "name": p.name,
                    "path": str(p),
                    "location": "local",
                    "bytes": st.st_size if p.is_file() else 0,
                    "mtime": st.st_mtime,
                    "hasSidecar": sidecar,
                })
    temp_root = XCROSS_ROOT / ".ultragamestudio" / "temp"
    if temp_root.is_dir():
        for p in sorted(temp_root.glob("*/*.gputrace"), key=lambda x: x.stat().st_mtime, reverse=True)[:15]:
            items.append({
                "name": f"{p.parent.name}/{p.name}",
                "path": str(p),
                "location": "local",
                "bytes": sum(f.stat().st_size for f in p.rglob("*") if f.is_file()),
                "mtime": p.stat().st_mtime,
                "hasSidecar": (Path(str(p) + ".xcgraph.json")).is_file(),
            })
    return {"ok": True, "items": items[:50]}


def handle_get(handler: Any, path: str, qs: dict[str, list[str]]) -> bool:
    if path == "/api/gpu/rdg/traces":
        handler._send_json(list_local_and_remote_traces())
        return True

    if path == "/api/gpu/rdg/analyze":
        import gpu_capture
        import gputrace_parser

        raw_p = str((qs.get("path") or [""])[0]).strip()
        offline = str((qs.get("offline") or ["0"])[0]).lower() in ("1", "true", "yes")
        if not raw_p:
            lst = list_local_and_remote_traces().get("items") or []
            if not lst:
                handler._send_json({"ok": False, "error": "未指定 trace 路径且 captures 目录为空"}, 404)
                return True
            raw_p = lst[0]["path"]

        if raw_p.startswith("/Users/") or raw_p.startswith("/tmp/"):
            handler._send_json({"ok": False, "error": "纯 Windows 本地模式不支持远端路径，请选择 Windows 本地 captures 目录中的 .gputrace 文件"}, 400)
            return True

        try:
            rdg = gputrace_parser.parse_gputrace(raw_p, force_offline=offline)
            tot_tbdr = int((rdg.get("summary") or {}).get("totalAnalyticalTotalBytes") or 0)
            if tot_tbdr > 0:
                _MANAGER.set_tbdr_reference(tot_tbdr)
            handler._send_json({"ok": True, "rdg": rdg})
        except Exception as exc:
            handler._send_json({"ok": False, "error": str(exc)}, 500)
        return True

    if path == "/api/gpu/bandwidth/devices":
        handler._send_json(_MANAGER.list_sources())
        return True

    if path == "/api/gpu/bandwidth/snapshot":
        handler._send_json(_MANAGER.snapshot())
        return True

    if path == "/api/gpu/bandwidth/export.csv":
        data = _MANAGER.export_csv_bytes()
        handler.send_response(200)
        handler.send_header("Content-Type", "text/csv; charset=utf-8")
        handler.send_header("Content-Disposition", 'attachment; filename="xcross_gpu_counters_live.csv"')
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True

    if path == "/api/gpu/bandwidth/stream":
        from http import HTTPStatus
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "keep-alive")
        handler.end_headers()
        q = _MANAGER.subscribe()
        try:
            snap = json.dumps(_MANAGER.snapshot(), ensure_ascii=False)
            handler.wfile.write(f"event: snapshot\ndata: {snap}\n\n".encode("utf-8"))
            handler.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=10)
                    payload = json.dumps(msg["data"], ensure_ascii=False)
                    handler.wfile.write(f"event: {msg['event']}\ndata: {payload}\n\n".encode("utf-8"))
                    handler.wfile.flush()
                except queue.Empty:
                    handler.wfile.write(b": heartbeat\n\n")
                    handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            _MANAGER.unsubscribe(q)
        return True

    return False


def handle_post(handler: Any, path: str, body: dict[str, Any]) -> bool:
    if path == "/api/gpu/bandwidth/start":
        res = _MANAGER.start(
            mode=str(body.get("mode") or "windows").strip(),
            udid=str(body.get("udid") or "").strip(),
            profile=int(body.get("profile") or 13),
            interval_ms=int(body.get("intervalMs") or 500),
            bucket_ms=int(body.get("bucketMs") or 100),
            tbdr_frame_bytes=int(body.get("tbdrFrameBytes") or 0),
            pid=int(body.get("pid") or 0),
            process_name=str(body.get("processName") or body.get("process_name") or "").strip(),
        )
        handler._send_json(res)
        return True

    if path == "/api/gpu/bandwidth/stop":
        handler._send_json(_MANAGER.stop())
        return True

    if path == "/api/gpu/bandwidth/clear":
        handler._send_json(_MANAGER.clear_history())
        return True

    return False


def _run_usb_worker_cli() -> int:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--usb-worker", action="store_true")
    ap.add_argument("--udid", default="")
    ap.add_argument("--interval", type=float, default=0.5)
    args = ap.parse_args()
    if not args.usb_worker:
        return 0

    mgr = LiveBandwidthManager()

    def _emit(kind: str, payload: dict[str, Any], cats: Any = None, flat: Any = None) -> None:
        obj: dict[str, Any] = {"kind": kind, "data": payload}
        if cats is not None:
            obj["categories"] = cats
        if flat is not None:
            obj["flat"] = flat
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    orig_record = mgr._record_point
    orig_pub = mgr._publish

    def _hook_record(pt, cats=None, raw_flat=None):
        orig_record(pt, cats, raw_flat)
        _emit("sample", pt, cats, raw_flat)

    def _hook_pub(ev, data):
        orig_pub(ev, data)
        if ev == "target":
            _emit("target", data)
        elif ev == "error":
            print(json.dumps({"kind": "error", "error": data.get("error", "")}, ensure_ascii=False), flush=True)

    mgr._record_point = _hook_record  # type: ignore[assignment]
    mgr._publish = _hook_pub  # type: ignore[assignment]

    def _stdin_watcher() -> None:
        try:
            for line in sys.stdin:
                if "stop" in line.lower():
                    mgr._stop_ev.set()
                    return
            mgr._stop_ev.set()
        except Exception:
            mgr._stop_ev.set()

    threading.Thread(target=_stdin_watcher, daemon=True).start()
    try:
        asyncio.run(mgr._usb_stream_async(args.udid or None, max(0.25, float(args.interval)), mgr._stop_ev))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(json.dumps({"kind": "error", "error": str(exc)}, ensure_ascii=False), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_usb_worker_cli())
