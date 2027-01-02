#!/usr/bin/env python3
"""
XCodeCross IDE Instruments / Profiler / Crash Artifact Parser

Opens and analyzes:
  - XCodeCross Instruments runs (directory with capture.json / report.html / CSVs)
  - capture.json, perfetto.json, *.speedscope.json, time-profile.xml, cpu.folded
  - Apple crash logs (*.ips JSON v2 and classic *.crash)
  - Apple bundles (*.trace, *.gputrace, *.xcresult) and *.wpaProfile / *.ktrace
  - Live `xcross instruments probe|counters|record` integration
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

from build_manager import XCROSS_CLI, XCROSS_ROOT


def inspect_profiler_artifact(raw_path: str | Path) -> dict[str, Any]:
    p = Path(raw_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Profiler artifact not found: {p}")

    # Directory run (xcross-runs/<ts>)
    if p.is_dir():
        ext = p.suffix.lower()
        if ext == ".gputrace":
            try:
                import gputrace_parser
                rdg = gputrace_parser.parse_gputrace(p)
                return {
                    "kind": "gputrace_rdg",
                    "path": str(p),
                    "name": p.name,
                    "summary": rdg.get("summary") or {},
                    "rdg": rdg,
                }
            except Exception:
                return _inspect_apple_bundle(p, "gputrace")
        if ext in (".trace", ".xcresult"):
            return _inspect_apple_bundle(p, ext.lstrip("."))
        if (p / "capture.json").exists():
            res = _parse_capture_json(p / "capture.json")
            res["run_dir"] = str(p)
            if (p / "report.html").exists():
                res["report_html"] = str(p / "report.html")
            res["artifacts"] = [
                {"name": f.name, "path": str(f), "size": f.stat().st_size}
                for f in sorted(p.iterdir())
                if f.is_file()
            ]
            return res
        if (p / "time-profile.xml").exists():
            return _parse_time_profile_xml(p / "time-profile.xml")
        return _inspect_apple_bundle(p, "folder")

    low = p.name.lower()
    ext = p.suffix.lower()

    if low == "capture.json" or ext == ".xcross-profile":
        res = _parse_capture_json(p)
        if (p.parent / "report.html").exists():
            res["report_html"] = str(p.parent / "report.html")
        return res
    if low.endswith(".speedscope.json") or ext == ".speedscope":
        return _parse_speedscope(p)
    if low == "perfetto.json" or ext == ".perfetto":
        return _parse_perfetto(p)
    if low == "time-profile.xml":
        return _parse_time_profile_xml(p)
    if ext == ".folded" or low == "cpu.folded":
        return _parse_folded(p)
    if ext in (".ips", ".crash"):
        return _parse_crash(p)
    if ext == ".wpaprofile":
        return _parse_wpaprofile(p)
    if ext == ".html":
        return {
            "kind": "report_html",
            "path": str(p),
            "name": p.name,
            "report_html": str(p),
            "summary": {"type": "HTML Instruments Report", "size_bytes": p.stat().st_size},
        }
    if ext == ".ktrace":
        raw = p.read_bytes()[:64]
        magic = raw[:4].hex()
        return {
            "kind": "ktrace",
            "path": str(p),
            "name": p.name,
            "summary": {"type": "Apple ktrace v3", "size_bytes": p.stat().st_size, "magic": f"0x{magic}"},
            "hex_preview": raw.hex(" "),
        }
    if ext in (".trace", ".gputrace", ".xcresult"):
        return _inspect_apple_bundle(p, ext.lstrip("."))

    # Fallback generic JSON/text inspect
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        if isinstance(data, dict) and ("traceEvents" in data or "samples" in data):
            return _parse_perfetto(p) if "traceEvents" in data else _parse_capture_json(p)
    except Exception:
        pass
    return {
        "kind": "raw_profiler",
        "path": str(p),
        "name": p.name,
        "summary": {"type": ext or "profiler", "size_bytes": p.stat().st_size},
        "preview": p.read_text(encoding="utf-8", errors="replace")[:8000],
    }


def _parse_capture_json(p: Path) -> dict[str, Any]:
    data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    meta = data.get("meta") or data.get("device") or {}
    samples = data.get("samples") or data.get("cpuSamples") or []
    counters = data.get("counters") or []
    gpu_derived = data.get("gpuDerivedCounters") or data.get("gpu_derived") or []
    hitches = data.get("hitches") or []
    hangs = data.get("hangs") or []
    metal_trace = data.get("metalTrace") or []

    # Aggregate top symbols from CPU samples if present
    self_counts: Counter[str] = Counter()
    incl_counts: Counter[str] = Counter()
    for s in samples:
        frames = s.get("frames") or s.get("stack") or []
        if not frames:
            continue
        top = frames[0]
        top_name = top.get("symbol") or top.get("name") or str(top) if isinstance(top, dict) else str(top)
        self_counts[top_name] += 1
        seen = set()
        for fr in frames:
            fn = fr.get("symbol") or fr.get("name") or str(fr) if isinstance(fr, dict) else str(fr)
            if fn not in seen:
                seen.add(fn)
                incl_counts[fn] += 1

    total = max(len(samples), 1)
    hotspots = [
        {
            "symbol": sym,
            "self_samples": self_counts.get(sym, 0),
            "total_samples": cnt,
            "pct": round(cnt * 100.0 / total, 2),
        }
        for sym, cnt in incl_counts.most_common(40)
    ]

    # Build time-series preview from counters
    series: list[dict[str, Any]] = []
    for c in counters[:120]:
        if isinstance(c, dict):
            series.append(c)

    return {
        "kind": "capture_json",
        "path": str(p),
        "name": p.name,
        "summary": {
            "type": "XCodeCross Instruments Capture",
            "device": meta.get("deviceName") or meta.get("productType") or meta.get("udid") or "iOS Device",
            "cpu_samples": len(samples),
            "counter_points": len(counters),
            "gpu_derived_count": len(gpu_derived),
            "hitches": len(hitches),
            "hangs": len(hangs),
            "metal_events": len(metal_trace),
            "keys": sorted(list(data.keys()))[:20],
        },
        "hotspots": hotspots,
        "series": series[:60],
        "gpu_derived": gpu_derived[:40] if isinstance(gpu_derived, list) else [],
        "raw_preview": json.dumps({k: data[k] for k in list(data.keys())[:8]}, indent=2, ensure_ascii=False)[:6000],
    }


def _parse_speedscope(p: Path) -> dict[str, Any]:
    data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    shared_frames = (data.get("shared") or {}).get("frames") or []
    profiles = data.get("profiles") or []
    self_w: Counter[str] = Counter()
    total_w: Counter[str] = Counter()
    total_samples = 0
    for prof in profiles:
        weights = prof.get("weights") or []
        for idx, stack in enumerate(prof.get("samples") or []):
            w = weights[idx] if idx < len(weights) else 1
            total_samples += w
            if stack:
                leaf = stack[-1]
                lname = shared_frames[leaf].get("name", f"frame#{leaf}") if leaf < len(shared_frames) else str(leaf)
                self_w[lname] += w
            seen = set()
            for fid in stack:
                if fid in seen:
                    continue
                seen.add(fid)
                fname = shared_frames[fid].get("name", f"frame#{fid}") if fid < len(shared_frames) else str(fid)
                total_w[fname] += w

    denom = max(total_samples, 1)
    hotspots = [
        {"symbol": sym, "self_samples": round(self_w.get(sym, 0), 2), "total_samples": round(w, 2), "pct": round(w * 100.0 / denom, 2)}
        for sym, w in total_w.most_common(50)
    ]
    return {
        "kind": "speedscope",
        "path": str(p),
        "name": p.name,
        "summary": {
            "type": "Speedscope Flamegraph",
            "exporter": data.get("exporter") or "",
            "profiles": len(profiles),
            "unique_frames": len(shared_frames),
            "total_weight": round(total_samples, 2),
        },
        "hotspots": hotspots,
    }


def _parse_perfetto(p: Path) -> dict[str, Any]:
    data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    events = data.get("traceEvents") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    cat_counts: Counter[str] = Counter()
    dur_by_name: Counter[str] = Counter()
    cnt_by_name: Counter[str] = Counter()
    for ev in events:
        if not isinstance(ev, dict):
            continue
        cat_counts[str(ev.get("cat") or "default")] += 1
        name = str(ev.get("name") or "")
        if name:
            cnt_by_name[name] += 1
            dur = ev.get("dur")
            if isinstance(dur, (int, float)):
                dur_by_name[name] += dur

    total_dur = max(sum(dur_by_name.values()), 1)
    hotspots = [
        {"symbol": name, "self_samples": cnt_by_name[name], "total_samples": round(dur / 1000.0, 2), "pct": round(dur * 100.0 / total_dur, 2)}
        for name, dur in dur_by_name.most_common(40)
    ]
    return {
        "kind": "perfetto",
        "path": str(p),
        "name": p.name,
        "summary": {
            "type": "Perfetto / Chrome Trace",
            "event_count": len(events),
            "categories": dict(cat_counts.most_common(12)),
        },
        "hotspots": hotspots,
    }


def _parse_time_profile_xml(p: Path) -> dict[str, Any]:
    tree = ET.parse(p)
    root = tree.getroot()
    rows = root.findall(".//row")
    self_c: Counter[str] = Counter()
    for row in rows:
        txt = " ".join(t.strip() for t in row.itertext() if t and t.strip())
        if txt:
            self_c[txt[:120]] += 1
    total = max(len(rows), 1)
    hotspots = [
        {"symbol": sym, "self_samples": cnt, "total_samples": cnt, "pct": round(cnt * 100.0 / total, 2)}
        for sym, cnt in self_c.most_common(40)
    ]
    return {
        "kind": "time_profile_xml",
        "path": str(p),
        "name": p.name,
        "summary": {"type": "WPA / Instruments Time Profile XML", "rows": len(rows)},
        "hotspots": hotspots,
    }


def _parse_folded(p: Path) -> dict[str, Any]:
    self_c: Counter[str] = Counter()
    total_c: Counter[str] = Counter()
    total = 0
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.rsplit(" ", 1)
        if len(parts) != 2 or not parts[1].isdigit():
            continue
        w = int(parts[1])
        total += w
        frames = parts[0].split(";")
        if frames:
            self_c[frames[-1]] += w
        for f in set(frames):
            total_c[f] += w
    denom = max(total, 1)
    hotspots = [
        {"symbol": sym, "self_samples": self_c.get(sym, 0), "total_samples": w, "pct": round(w * 100.0 / denom, 2)}
        for sym, w in total_c.most_common(50)
    ]
    return {
        "kind": "folded",
        "path": str(p),
        "name": p.name,
        "summary": {"type": "Folded Flamegraph Stacks", "total_samples": total},
        "hotspots": hotspots,
    }


def _parse_crash(p: Path) -> dict[str, Any]:
    text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    # Apple JSON v2 .ips format: line 1 is header JSON, rest is body JSON
    if lines and lines[0].lstrip().startswith("{"):
        try:
            header = json.loads(lines[0])
            body = json.loads("\n".join(lines[1:])) if len(lines) > 1 else {}
            exc = body.get("exception") or {}
            fault_idx = body.get("faultingThread", 0)
            threads = body.get("threads") or []
            crashed_frames = []
            if isinstance(threads, list) and 0 <= fault_idx < len(threads):
                imgs = body.get("usedImages") or []
                for idx, fr in enumerate(threads[fault_idx].get("frames") or []):
                    img_idx = fr.get("imageIndex", -1)
                    img_name = imgs[img_idx].get("name", "?") if 0 <= img_idx < len(imgs) else "?"
                    crashed_frames.append({
                        "index": idx,
                        "module": img_name,
                        "symbol": fr.get("symbol") or f"+0x{fr.get('imageOffset', 0):x}",
                        "source_file": fr.get("sourceFile") or "",
                        "source_line": fr.get("sourceLine") or 0,
                    })
            return {
                "kind": "crash_ips",
                "path": str(p),
                "name": p.name,
                "summary": {
                    "type": "Apple Crash Report (.ips JSON v2)",
                    "app_name": header.get("app_name") or body.get("procName") or "",
                    "bundle_id": header.get("bundleID") or "",
                    "os_version": header.get("os_version") or "",
                    "exception": f"{exc.get('type', '')} ({exc.get('signal', '')})",
                    "faulting_thread": fault_idx,
                },
                "frames": crashed_frames,
                "raw_preview": text[:8000],
            }
        except Exception:
            pass

    # Classic text .crash report
    exc = ""
    proc = ""
    for ln in lines[:40]:
        if ln.startswith("Process:"):
            proc = ln.split(":", 1)[1].strip()
        elif ln.startswith("Exception Type:"):
            exc = ln.split(":", 1)[1].strip()
    return {
        "kind": "crash_text",
        "path": str(p),
        "name": p.name,
        "summary": {"type": "Apple Crash Report (.crash)", "process": proc, "exception": exc},
        "raw_preview": text[:12000],
    }


def _parse_wpaprofile(p: Path) -> dict[str, Any]:
    text = p.read_text(encoding="utf-8", errors="replace")
    return {
        "kind": "wpaprofile",
        "path": str(p),
        "name": p.name,
        "summary": {"type": "Windows Performance Analyzer Profile (.wpaProfile)", "size_bytes": p.stat().st_size},
        "raw_preview": text[:12000],
    }


def _inspect_apple_bundle(p: Path, btype: str) -> dict[str, Any]:
    files = []
    total_size = 0
    plist_meta: dict[str, Any] = {}
    if p.is_dir():
        for f in sorted(p.rglob("*")):
            if f.is_file():
                sz = f.stat().st_size
                total_size += sz
                rel = f.relative_to(p).as_posix()
                files.append({"rel": rel, "path": str(f), "size": sz})
                if f.name in ("Info.plist", "metadata.plist", "device-info.plist") and not plist_meta:
                    try:
                        raw = plistlib.loads(f.read_bytes())
                        plist_meta = {str(k): str(v)[:160] for k, v in list(raw.items())[:20]} if isinstance(raw, dict) else {}
                    except Exception:
                        pass
    return {
        "kind": f"bundle_{btype}",
        "path": str(p),
        "name": p.name,
        "summary": {
            "type": f"Apple .{btype} Bundle",
            "file_count": len(files),
            "total_size_bytes": total_size,
            "metadata": plist_meta,
        },
        "files": files[:150],
    }


def run_instruments_cli(action: str, extra_args: list[str] | None = None) -> dict[str, Any]:
    cmd = [sys.executable, str(XCROSS_CLI), "instruments", action]
    if extra_args:
        cmd.extend(extra_args)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    p = subprocess.run(cmd, cwd=str(XCROSS_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    return {
        "ok": p.returncode == 0,
        "returncode": p.returncode,
        "command": " ".join(cmd),
        "stdout": p.stdout,
        "stderr": p.stderr,
    }
